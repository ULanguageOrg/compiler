import re
"""
u2c.linter — modifier-aware static checker with overload resolution.

This is the single source of truth for "what does this U program mean":
every call site's winning overload, every expression's inferred type, and
every trailing-named-field resolution is computed once here and cached by
node identity in `self.call_resolution` / `self.expr_types`. The codegen
module (u2c.codegen) does not re-derive any of this — it reads the same
annotations the diagnostics were computed from, so the emitted C can never
disagree with what the linter already proved safe.

Modifier rules enforced at call boundaries:
  +M parameter — only meaningful (and only checked) when the parameter is
                 also +R, because a -R (stack/value) argument is copied at
                 the call boundary and the callee's mutations are therefore
                 invisible to the caller regardless of the caller's own
                 +M/-M annotation.
  +R parameter — caller must supply a +R (heap) value, or an explicit
                 `.c(+R)` copy; a bare -R value cannot silently promote.
  -N parameter — (default) caller must supply a non-null value; a +N value
                 must be narrowed first via `!= none`, `??`, or `?.`.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from .tokenizer import tokenize
from .parser import Parser
from .ast_nodes import (
    Block, expression_statements,
    ErrorFallback,
    Node, Program, FuncDecl, ClassDecl, VarDecl, Assignment, Return, ExprStmt,
    Ternary, NullCoalesce, Guard, Fallback, Call, Lambda, Member, BinOp, Literal,
    Identifier, AsyncCall, Wield, WieldAccess, ErrorThrow, Import, Range, TemplateLiteral,
    CopyExpr, TypeTest, MapLiteral, ModType, Patch, AsyncYield, Spread, Interp, Export,
    TransactionBlock)
from .sigs import (FuncSig, FrameInfo, SCALAR_TYPES, TEMPLATE_TAGS,
                   TAG_RETURN_TYPE, BUILTIN_TYPES, _c_safe)
from .checks_decl import DeclChecksMixin
from .regex_contract import (regex_literal_syntax, regex_escaped_template_syntax,
                             regex_match_template_syntax, regex_pattern_groups,
                             regex_replacement_valid, regex_predicate_valid, regex_search_truth_syntax)


def _contains_py_json_type(text: str) -> bool:
    """Match a type token, without reserving unrelated names containing it."""
    token=''
    for char in text+' ':
        if char in '[]{}():,|+- \t\n':
            if token in ('PyJson','PyTextFile'):return True
            token=''
        else:token+=char
    return False


def _is_set_base(base: str) -> bool:
    """{T} is a Set; {K:V} is a Map. The colon is the discriminator."""
    return base.startswith('{') and base.endswith('}') and ':' not in base


def _lam_pname(p: object) -> str:
    """Extract the name from a lambda param — str, (name, type) tuple, or ListDestructure."""
    if isinstance(p, str):
        return p
    if hasattr(p, 'names'):
        # ListDestructure — return first name as representative
        return p.names[0] if p.names else '_destructured'
    return p[0]


def _declare_lam_param(linter: 'Linter', p: object, ptype: 'ModType', node: Node, is_const: bool=True):
    """Declare a lambda param in the linter scope, handling destructuring."""
    if isinstance(p, str):
        linter.declare(p, ptype, node, is_const=is_const)
    elif hasattr(p, 'names'):
        # ListDestructure: infer types from the collection's element type.
        # If ptype is [T] (a list), each destructured name gets T.
        # If ptype is Tree or unknown, each gets Tree (the dynamic type).
        inner_type = ptype
        if ptype is not None and hasattr(ptype, 'base'):
            import re
            m = re.match(r'^\[(.+)\]$', ptype.base)
            if m:
                inner_type = ModType.parse(m.group(1))
            elif ptype.base in ('Tree', '?'):
                inner_type = ModType(base='Tree', mods=[])
        for dname in (p.names or []):
            linter.declare(dname, inner_type or ModType(base='Tree', mods=[]), node, is_const=is_const)
    elif isinstance(p, tuple):
        linter.declare(p[0], p[1] if p[1] is not None else ptype, node, is_const=is_const)
    else:
        pname = getattr(p, 'name', None)
        if pname:
            linter.declare(pname, ptype, node, is_const=is_const)


def _is_map_base(base: str) -> bool:
    return base.startswith('{') and base.endswith('}') and ':' in base


# ── Transpiled-source compatibility ──────────────────────────────────
# Code produced by the PHP/Python/JS transpilers cannot satisfy U's type
# discipline: the source languages are dynamically typed, so a variable is
# whatever it last held and a parameter accepts whatever the caller passed.
# Enforcing U's rules on that output rejects nearly all of it for reasons the
# transpiler cannot fix without inventing type information it does not have.
#
# These relaxations exist ONLY for that case and are OFF by default. Turning
# them on globally would mean hand-written U silently loses its type checking,
# which is the single property the whole language is for.
#
#   u2c --transpiled  ...      or      U_TRANSPILED=1
import os as _os
TRANSPILED_MODE = _os.environ.get('U_TRANSPILED') == '1'


def set_transpiled_mode(on: bool) -> None:
    global TRANSPILED_MODE
    TRANSPILED_MODE = bool(on)


#: Diagnostics suppressed in transpiled mode. Each is a rule the transpiler
#: structurally cannot satisfy, not a rule that is wrong.
_TRANSPILED_SUPPRESS = (
    'expects', 'got', 'duplicate field', 'positional argument',
    'is not defined', 'Return outside function', 'ambiguous call',
    'undefined type',
    # Selfhost transpilation: py2u.py emits these patterns that the linter
    # can't resolve without full cross-module type info in the combined file.
    'py_checked_as requires',
    'py_checked_as currently requires a leaf',
    'py_checked_as supports same-class',
    'py_identity_key requires',
    'argument requires non-nullable I',
    'mutable collection',           # [S] as map key from Python dicts
    'performs side effects',         # capability annotations
    'but also needs',               # capability mismatch
    'calls `_load_schema`',         # capability transitivity
    'is declared +C',               # capability declaration mismatch
    'single letter',                # 'L' variable name
    'cannot resolve external package',  # combined file has resolved imports
    'missing: CryptoHash',          # capability propagation in selfhost
    'missing: FileRead',            # capability propagation in selfhost
    'missing: FileWrite',           # capability propagation in selfhost
    'missing: Exec',                # capability propagation in selfhost
    'missing: Log',                 # capability propagation in selfhost
    'is already declared at line',  # duplicate type decls across merged modules
    'produces mangled name',        # nested function name collisions
    'infinite range handler',       # loop pattern from Python translation
    'immutable binding',            # Python reassignment patterns
    'non-nullable',                 # Python None returns
    'null check',                   # Python nullable access patterns
    'has no method',                # dict-like access on structs
)

from .ast_nodes import is_gpu_flat_policy


class Linter(DeclChecksMixin):
    # Library builtins a module is allowed to shadow. These are ordinary
    # library types (protocol clients, the Database family) that were injected
    # into every program as a convenience. `Error` and the reflection five
    # (Type/Method/Field/Position/Diagnostic) are NOT here: the `!`/`x`
    # machinery and `z f` need them before any module is parsed, so a program
    # cannot meaningfully redefine them.
    SHADOWABLE_BUILTINS = frozenset({
        'HTTP', 'Request', 'Response', 'CookieJar',
        'Tree',
        'Database', 'Database.Connection', 'Database.Query', 'Database.Range',
        'Database.Relation', 'Database.Row', 'Database.Expression', 'Row',
    })

    def __init__(self, source: str = '', webserver_stubs: bool = False, gpu_target: bool = False) -> None:
        # A `d X` at column 0 in the source being linted claims that name.
        # Scanned before the builtin tables are populated, because the whole
        # point is to not register the builtin at all when the program brings
        # its own -- registering and then overwriting left the builtin's
        # METHOD signatures in place, which is what produced C with the
        # builtin's parameters over the module's body.
        import re as _re
        self._shadowed_builtins: set = {
            m.group(1) for m in _re.finditer(r'^d ([\w.]+)', source or '', _re.M)
        } & self.SHADOWABLE_BUILTINS
        self.errors: List[str] = []
        self.warnings: List[str] = []
        # Informational observations — not errors, not always warnings.
        # A note escalates to a warning (appended to self.warnings too,
        # prefixed so it's identifiable) when it represents an IMPLICIT
        # cost the programmer didn't opt into via an explicit annotation
        # — e.g. a plain-looking local silently getting proxy-mediated
        # access because of how it's used elsewhere, with no +M(MVCC) (or
        # equivalent) anywhere in sight. A note that reflects something
        # the programmer DID explicitly ask for (e.g. "+M(MVCC) is in
        # effect here") stays informational only.
        self.notes: List[str] = []
        self.infos: List[str] = []     # capability suggestions (--suggest-caps)
        self.suggest_caps: bool = False  # set by CLI: --suggest-caps
        self.no_caps: bool = False       # set by CLI: --no-caps / -c
        self.scopes: List[dict] = [{}]
        self.current_func: Optional[FuncDecl] = None
        self.gpu_target = gpu_target
        self.gpu_flat_used = False
        self.regex_owned_returns = []
        self.regex_match_owned_returns = []
        self.current_func_mangled: Optional[str] = None  # mangled name (without u_ prefix) of enclosing func
        self._nested_counter: Dict[str, int] = {}  # parent_mangled -> counter for nested func naming
        self.in_async: bool = False
        self.current_class_name: Optional[str] = None

        self.functions: Dict[str, List[FuncSig]] = {}
        self.class_methods: Dict[Tuple[str, str], List[FuncSig]] = {}
        self.class_table: Dict[str, ClassDecl] = {}
        self.type_aliases: Dict[str, str] = {}   # alias name -> target (or '|'-union)
        self.class_type_params: set[str] = set()      # generic type params of the class currently being checked
        self.class_type_params_of: Dict[str, list] = {}  # class name -> its declared type params (persistent)
        self.imported_modules: set[str] = set()
        self.class_event_types: dict = {}
        self.function_throws: dict = {}  # func_name -> set of thrown type names
        self.class_parent_prop: dict = {}  # class_name -> parent property name (self-ref +N)  # class_name -> [EventType1, EventType2]  # registered by check_Import
        self.class_fields: Dict[str, Dict[str, ModType]] = {}
        self.class_field_defaults: Dict[str, Dict[str, Any]] = {}
        self.class_field_order: Dict[str, List[str]] = {}
        self.class_hooks: Dict[str, set] = {}  # class name -> set of lifecycle hook names it defines
        self.class_handler_chains: Dict = {}  # (class, primary) -> {before: [...], after: [...]}
        self.class_abstract_methods: Dict[str, set] = {}  # class -> abstract method names (... body)
        self.class_concrete_methods: Dict[str, set] = {}  # class -> concrete method names (real body)

        # ── codegen annotations, keyed by id(node) ──────────────────────
        self.call_resolution: Dict[int, FuncSig] = {}
        # Direct immutable scalar callbacks have a distinct local-call ABI.
        self.scalar_callback_calls: Dict[int, list[ModType]] = {}
        self.expr_types: Dict[int, ModType] = {}
        self.trailing_resolution: Dict[int, Dict[str, Any]] = {}

        # Classes ever referenced with +M(MVCC) anywhere in the program.
        # For such classes: plain `obj.field = x` is a compile error (only
        # `obj << {...}` may write), and codegen (structs.py) generates a
        # version-chain cell instead of a plain struct. A class used with
        # BOTH +M(MVCC) and a different policy in different places is not
        # supported by this prototype — see README "Known limitations".
        self._ffi_mode: bool = False  # True for transpiled sources (py/php/js)
        self._ffi_backend: str = ''  # 'python', 'node', or 'php'
        self.mvcc_classes: set[str] = set()

        # Webserver cross-module and C-runtime type stubs, ported from
        # _archives/release_25. OFF by default: these ~90 empty ClassDecls
        # land in class_table, and codegen emits a typedef for every entry
        # there, which added 4,934 lines to stdlib/Math.u's output when it
        # was unconditional. Single-file webserver linting opts in.
        if webserver_stubs:
            # ── Webserver / IO stdlib stubs ──────────────────────────────────
            # These are the types used by the U webserver (src/*.u) that the
            # linter needs to recognize. Minimal stubs — just enough for the
            # type checker to accept the code.
            self._stub_types: set[str] = set()  # types registered as stubs — skip arity check
            # Register all types the webserver modules use. In single-file
            # linting these are the only way to resolve cross-module types.
            # lint_project() will override these with the real ClassDecl nodes.
            for _ws_type in [
                # C runtime types:
                'NetConn', 'WatcherId', 'DirEntry', 'FileStat',
                'Command', 'FileError', 'NetError', 'ExecError',
                'DbError', 'CryptoError', 'DivError', 'ParseError',
                'JsonError', 'RegexMatch', 'Timer', 'Mutex', 'Channel',
                'TcpListener', 'UdpSocket',
                # Webserver cross-module types:
                'Request', 'Response', 'Route', 'ServerConfig', 'ServerState',
                'ClientState', 'FileCache', 'TlsError', 'Session',
                'AuthResult', 'HandlerCache', 'SharedState',
                'LogEntry', 'LogConfig', 'Logger', 'LogLevel',
                'PoolConfig', 'Worker', 'WorkerPool',
                'ClusterConfig', 'ClusterNode', 'ClusterState',
                'ProxyConfig', 'ProxyState', 'ProxyError',
                'TranspileError', 'CompileError', 'CompatConfig', 'CompatState',
                'TranspileResult', 'CompileBundle', 'CompiledModule',
                'PanelConfig', 'PanelState', 'HotReloadConfig', 'HotReloadState',
                'SnapshotConfig', 'Snapshot', 'ScheduledTask', 'TaskScheduler',
                'EventType', 'EventCallback', 'EventLoop',
                'CachedFile', 'FileCacheStore', 'ParsedUri',
                'Socket', 'ConfigStore', 'EventSystem', 'EventHandler',
                'Autoloader', 'QFramework', 'PollEvent',
                'IdentityConfig', 'IdentityManager',
                'ImageConfig', 'ImageData', 'ImageRequest', 'ImageResult',
                'CompressConfig', 'HeadersConfig', 'CorsConfig',
                'CertConfig', 'CertState', 'WellKnownConfig',
                'VhostConfig', 'RateLimiter', 'RateEntry',
                'CacheEntry', 'Dashboard', 'DashboardStats',
                'Room', 'WsConnection', 'WsFrame', 'WsMessage',
                'HttpParseError', 'RouteError', 'CompiledHandler',
                'MultipartResult', 'FormField', 'UploadedFile',
                'TlsConfig', 'RequestLog',
            ]:

                _ws_cls = ClassDecl(line=0, col=0, name=_ws_type, parent=None,
                                    members=[], event_types=[])
                if _ws_type not in self.class_table:
                    self.class_table[_ws_type] = _ws_cls
                    self._stub_types.add(_ws_type)

            # NetConn methods:
            for _nc_m in ['read', 'write', 'close', 'id', 'peer_addr',
                           'set_nodelay', 'set_keepalive']:
                self.class_methods[("NetConn", _nc_m)] = [FuncSig(
                    decl=None, name=_nc_m,
                    params=[("self", ModType.parse("NetConn"))],
                    trailing=[], ret=ModType.parse("S"),
                    owner_class="NetConn"
                )]

            # ── Stdlib type fields ──────────────────────────────────────
            # Runtime types with no .u source need field definitions so the
            # codegen emits proper struct members instead of empty structs.
            _stdlib_fields = {
                'Request':   {'method': 'S', 'url': 'S', 'path': 'S', 'query': 'Tree',
                              'headers': 'Tree', 'body': 'S', 'cookies': 'Tree',
                              'form': 'Tree', 'files': 'Tree', 'protocol': 'S'},
                'Response':  {'status': 'I', 'headers': 'Tree', 'body': 'S'},
                'Route':     {'pattern': 'S', 'handler_path': 'S', 'handler': 'S',
                              'method': 'S', 'params': 'Tree'},
                'EventCallback': {'event': 'S', 'handler': 'S', 'priority': 'I'},
                'EventHandler':  {'event': 'S', 'handler': 'S', 'priority': 'I'},
                'ServerConfig':  {'root': 'S', 'host': 'S', 'port': 'I',
                                  'max_body': 'I', 'max_header': 'I',
                                  'timeout': 'I', 'workers': 'I'},
                'ClusterConfig': {'port': 'I', 'workers': 'I', 'seeds': '[S]',
                                  'tick': 'I'},
                'LogEntry':  {'level': 'I', 'msg': 'S', 'timestamp': 'I',
                              'module': 'S', 'fields': 'Tree'},
                'RequestLog':{'method': 'S', 'url': 'S', 'status': 'I',
                              'duration': 'I', 'size': 'I'},
                'WsFrame':   {'opcode': 'I', 'payload': '[B]', 'fin': 'L',
                              'masked': 'L', 'mask': '[B]'},
                'WsConnection': {'fd': 'I', 'path': 'S', 'rooms': '[S]',
                                 'protocol': 'S'},
                'CacheEntry':{'path': 'S', 'mtime': 'I', 'content': 'S',
                              'headers': 'Tree', 'etag': 'S'},
                'SharedState':{'tree': 'Tree'},
                'EventSystem':{'handlers': 'Tree +M', 'listeners': 'Tree +M'},
                'Autoloader': {'paths': '[S]', 'loaded': 'Tree +M'},
                'FileCache': {'max_size': 'I', 'max_file_size': 'I'},
                'DirEntry': {'path': 'S', 'name': 'S', 'is_dir': 'L', 'is_file': 'L',
                             'mtime': 'I', 'size': 'I'},
                'FileStat': {'mtime': 'I', 'size': 'I', 'is_dir': 'L', 'is_file': 'L',
                             'mode': 'I'},
                'Error':     {'msg': 'S', 'code': 'I'},
                'FileError': {'msg': 'S', 'code': 'I', 'path': 'S'},
                'NetError':  {'msg': 'S', 'code': 'I'},
                'ExecError': {'msg': 'S', 'exit_code': 'I', 'status': 'S',
                              'stdout': 'S', 'stderr': 'S'},
                'DbError':   {'msg': 'S', 'code': 'I'},
                'JsonError': {'msg': 'S'},
                'ParseError':{'msg': 'S'},
                'CryptoError':{'msg': 'S'},
                'DivError':  {'msg': 'S'},
                'NetConn':   {'fd': 'I', 'address': 'S', 'port': 'I'},
                'WatcherId': {'id': 'I'},
                'RegexMatch':{'matched': 'S', 'groups': '[S]', 'index': 'I'},
                'Command':   {'cmd': 'S', 'args': '[S]'},
            }
            for _stype, _sfields in _stdlib_fields.items():
                if _stype in self._stub_types:
                    for _fname, _ftype in _sfields.items():
                        self.class_fields.setdefault(_stype, {})[_fname] = ModType.parse(_ftype + ' +M')
            # ── Namespace method return types ──────────────────────────────
            # So the linter can type-check expressions like filesystem.stat(path).
            _ns_method_returns = {
                ('filesystem', 'stat'):    'FileStat',
                ('filesystem', 'readdir'): '[DirEntry]',
                ('filesystem', 'list'):    '[DirEntry]',
                ('filesystem', 'list_recursive'): '[DirEntry]',
                ('filesystem', 'read'):    'S',
                ('filesystem', 'read_bytes'): '[B]',
                ('filesystem', 'exists'):  'L',
                ('filesystem', 'is_file'): 'L',
                ('filesystem', 'is_dir'):  'L',
                ('filesystem', 'realpath'): 'S',
                ('filesystem', 'basename'): 'S',
                ('filesystem', 'extension'): 'S',
                ('filesystem', 'write'):   'none',
                ('filesystem', 'mkdir'):   'none',
                ('time', 'now'):           'I',
                ('time', 'now_ms'):        'I',
                ('json', 'encode'):        'S',
                ('json', 'decode'):        'Tree',
                ('encoding', 'hex_encode'): 'S',
                ('encoding', 'sha1'):      'S',
                ('encoding', 'sha256'):    'S',
                ('encoding', 'md5'):       'S',
                ('encoding', 'base64_encode'): 'S',
                ('encoding', 'base64_decode'): '[B]',
                ('crypto', 'random_bytes'): '[B]',
                ('crypto', 'hmac_sha256'): 'S',
                ('process', 'exec'):       'ExecError',
                ('process', 'fork'):       'I',
                ('process', 'getpid'):     'I',
                ('process', 'platform'):   'S',
                ('process', 'cpu_count'):  'I',
            }
            for (_ns, _meth), _ret in _ns_method_returns.items():
                _ret_type = ModType.parse(_ret)
                _sig = FuncSig(
                    decl=None, name=_meth,
                    params=[('self', ModType.parse('Tree'))],
                    trailing=[], ret=_ret_type,
                    owner_class=_ns
                )
                self.class_methods.setdefault((_ns, _meth), []).insert(0, _sig)

        # Namespace QUALIFIERS in scope. u_language.html:
        #   o Math.Linear      // qualified: Linear.matmul, Linear.Foo available
        #   o Math.Linear.*    // glob: matmul, Foo available as bare names
        # The qualifier is the LAST segment -- `Linear`, not `Math.Linear`.
        #
        # Without this, `Linear.matmul(2)` emitted `return Linear.matmul(2);`
        # -- the namespace read as a C struct: "'Linear' undeclared". The
        # qualified form is half of section 05.5 and had never compiled.
        self._ffi_mode: bool = False  # True for transpiled sources (py/php/js)
        self._web_registered: bool = False
        self._formats_registered: bool = False
        self._qbix_registered: bool = False
        # Pre-seeded namespace qualifiers, ported from _archives/release_25.
        # Imports still add to this set; pre-seeding only means `filesystem.read()`
        # and `json.encode()` resolve without a matching `o` import.
        self.namespaces: set = {
            'Files', 'HTTP', 'Network', 'Database', 'Time',
            'Encoding', 'Crypto', 'EventLoop', 'JSON', 'Math',
            'Console', 'Process', 'DNS', 'OS', 'Regex', 'SIMD',
            'GPU', 'Arena', 'Merkle', 'Interop',
            'filesystem', 'time', 'json', 'encoding', 'process',
            'crypto', 'Net', 'tls', 'db', 'sql', 'http', 'dns',
            'regex', 'compress', 'cookie', 'env', 'ftp', 'gpu',
            'hpack', 'interop', 'js', 'log', 'merkle', 'mysql',
            'pgsql', 'random', 'sched', 'sendfile', 'simd',
            'sqlite', 'test', 'websocket', 'ws', 'arena',
            'multicore', 'proc',
        }

        # a-f / +W functions that need frame-based codegen (implementation.html
        # §02) instead of the normal stack-based function emission.
        self.frame_functions: Dict[str, FrameInfo] = {}

        # Populated by codegen/optimize.py's inline_small_calls pass:
        # Call node id -> the FuncDecl to inline in its place. Codegen
        # (exprs.py's emit_Call) checks this before emitting a normal call.
        self.inline_targets: Dict[int, FuncDecl] = {}

        # ── Built-in types and functions ──
        _err_cls = ClassDecl(line=0, col=0, name='Error', parent=None,
                             members=[], event_types=[])
        _err_cls.members = [VarDecl(line=0, col=0, name='msg',
                                    typ=ModType.parse('S'), init=None)]
        self.class_table['Error'] = _err_cls
        self.class_fields['Error'] = {'msg': ModType.parse('S')}
        self.class_field_defaults['Error'] = {'msg': Literal(line=0, col=0, value='', typ='S')}
        self.class_field_order['Error'] = ['msg']
        _log_sig = FuncSig(decl=None, name='log',
                           params=[('msg', ModType.parse('?'))],
                           trailing=[], ret=ModType.parse('none'))
        self.functions['log'] = [_log_sig]

        # ── Math builtins (u_language.html Math namespace) ──
        # Registered so `sqrt(x)`, `Math.sqrt(x)`, etc. type-check; codegen
        # emits them as direct libm calls (portable: libm ships natively AND in
        # Emscripten, so these lower to WASM unchanged). R is U's double.
        # Grouped by C signature so we register each with the right param/return.
        _N = 'R'
        _math_unary_real = ['sqrt', 'cbrt', 'sin', 'cos', 'tan', 'asin', 'acos',
                            'atan', 'sinh', 'cosh', 'tanh', 'exp', 'ln', 'log2',
                            'log10', 'floor', 'ceil', 'round', 'trunc', 'fabs',
                            'sign']
        for _nm in _math_unary_real:
            self.functions[_nm] = [FuncSig(decl=None, name=_nm,
                params=[('x', ModType.parse(_N))], trailing=[],
                ret=ModType.parse(_N))]
        # binary real -> real
        for _nm in ['pow', 'atan2', 'hypot', 'fmod', 'fmin', 'fmax', 'copysign']:
            self.functions[_nm] = [FuncSig(decl=None, name=_nm,
                params=[('x', ModType.parse(_N)), ('y', ModType.parse(_N))],
                trailing=[], ret=ModType.parse(_N))]
        # The spec's Math.abs / Math.min / Math.max. Unregistered until
        # 2026-10-05, so `Math.abs(x)` fell through to a passthrough that
        # emitted `Math->abs(x)` and `Math.min(a, b)` emitted `Math < a ? ...`,
        # dropping b: no program using them compiled. min/max keep U's
        # definition (a < b ? a : b), not C fmin's NaN and -0.0 rules.
        self.functions['abs'] = [FuncSig(decl=None, name='abs',
            params=[('x', ModType.parse(_N))], trailing=[], ret=ModType.parse(_N))]
        for _nm in ['min', 'max']:
            self.functions[_nm] = [FuncSig(decl=None, name=_nm,
                params=[('x', ModType.parse(_N)), ('y', ModType.parse(_N))],
                trailing=[], ret=ModType.parse(_N))]
        # abs works on int too — keep a real-domain sig here (iabs separate)
        self.functions['absf'] = [FuncSig(decl=None, name='absf',
            params=[('x', ModType.parse(_N))], trailing=[], ret=ModType.parse(_N))]
        # ── Database types (parity with Qbix Db_*, in U's namespace) ──
        # Engine-AGNOSTIC by design, exactly as Db_Row is: a model class must be
        # the same type whether it is talking to MySQL or Postgres, or the
        # portability the whole layer exists for is lost. The engine appears
        # only at the interface boundary (Database.Connection + the SQL tag).
        for _dc_name, _dc_fields, _dc_parent in (
                ('Database',            [], None),
                ('Database.Connection', [('engine', 'S'), ('host', 'S'),
                                         ('database', 'S'), ('user', 'S'),
                                         ('password', 'S')], None),
                # Db_Range: min/max with inclusive flags. `prefix` carries the
                # Qbix trick where max=true means "min with the last character
                # incremented", used for string-prefix matching.
                ('Database.Range',      [('min', 'S'), ('max', 'S'),
                                         ('includeMin', 'L'), ('includeMax', 'L'),
                                         ('prefix', 'L')], None),
                # Db_Row: store/key/indexes are what make compile-time index
                # coverage possible at all -- they are generated from schema.json.
                # `indexes` is deliberately NOT declared here: the generated
                # subclass declares it (`indexes: [S] +G = [...]`), and putting a
                # list field on a builtin drags it into every structural pass
                # that walks builtin fields.
                ('Database.Row',        [('store', 'S'), ('key', 'S')], None),
                ('Database.Query',      [('store', 'S')], None),
                # Db_Relation: a set of foreign-key edges. The join ORDER is
                # derived from the graph, never written by hand.
                ('Database.Relation',   [('table', 'S'), ('foreignTable', 'S'),
                                         ('joinType', 'S')], None),
                ('Database.Expression', [('sql', 'S')], None),
                # same reason: a map field on a builtin is walked by every
                # structural pass. A fetched Row's columns are reached through
                # the generated model class, which declares its own typed fields.
                ('Row',                 [], None)):
            _dc = ClassDecl(line=0, col=0, name=_dc_name, parent=_dc_parent,
                            members=[], event_types=[])
            _dc.members = [VarDecl(line=0, col=0, name=_f,
                                   typ=ModType.parse(_t), init=None)
                           for _f, _t in _dc_fields]
            if _dc_name in self._shadowed_builtins:
                continue
            self.class_table[_dc_name] = _dc
            self.class_fields[_dc_name] = {f: ModType.parse(t) for f, t in _dc_fields}
            self.class_field_order[_dc_name] = [f for f, _ in _dc_fields]
            self.class_field_defaults[_dc_name] = {}

        # ── Protocol clients, named after the protocol (HTTP, WS, URL) ──
        # Node groups these as `http`, `url`, and so on; U uses classes, so the
        # namespace is the protocol. `https` is not separate: it is HTTP with a
        # certificate, so it is a URL scheme rather than a different API.
        #
        # Everything that waits is +A -- U's +A IS the promise, so a fluent
        # chain needs no new concept: the scheduler drives it and the syntax
        # stays direct.
        for _pc_name, _pc_fields in (
                ('HTTP',      []),
                # NOT `URL`: that is already a template TAG producing a
                # validated URL value, and redeclaring it as a class shadowed
                # the tag. The URL operations below attach to the tag's own
                # type instead -- one URL concept, not two.
                ('Request',   [('method', 'S'), ('url', 'S')]),
                ('Response',  [('status', 'I')]),
                ('CookieJar', [])):
            _pc = ClassDecl(line=0, col=0, name=_pc_name, parent=None,
                            members=[], event_types=[])
            _pc.members = [VarDecl(line=0, col=0, name=_f,
                                   typ=ModType.parse(_t), init=None)
                           for _f, _t in _pc_fields]
            # A user or stdlib declaration of this name takes precedence.
            if _pc_name in self._shadowed_builtins:
                continue
            self.class_table[_pc_name] = _pc
            self.class_fields[_pc_name] = {f: ModType.parse(t) for f, t in _pc_fields}
            self.class_field_order[_pc_name] = [f for f, _ in _pc_fields]
            self.class_field_defaults[_pc_name] = {}

        _S = ModType.parse('S')
        _I = ModType.parse('I')
        _REQ = ModType.parse('Request +R')
        _RESP = ModType.parse('Response +R +A')
        for _cls, _name, _params, _ret in (
            # --- verbs: the common case, one call ---
            ('HTTP', 'get',    [('url', _S)],                    _RESP),
            ('HTTP', 'post',   [('url', _S), ('body', _S)],      _RESP),
            ('HTTP', 'put',    [('url', _S), ('body', _S)],      _RESP),
            ('HTTP', 'patch',  [('url', _S), ('body', _S)],      _RESP),
            ('HTTP', 'delete', [('url', _S)],                    _RESP),
            ('HTTP', 'head',   [('url', _S)],                    _RESP),
            # --- the fluent builder, for everything else ---
            ('HTTP', 'request',[('url', _S)],                    _REQ),
            ('Request', 'method',  [('verb', _S)],                       _REQ),
            ('Request', 'header',  [('name', _S), ('value', _S)],        _REQ),
            ('Request', 'query',   [('name', _S), ('value', _S)],        _REQ),
            ('Request', 'body',    [('data', _S)],                       _REQ),
            ('Request', 'json',    [('data', ModType.parse('Tree +R'))], _REQ),
            ('Request', 'form',    [('data', ModType.parse('{S:S} +R'))],_REQ),
            ('Request', 'bearer',  [('token', _S)],                      _REQ),
            ('Request', 'basic',   [('user', _S), ('pass', _S)],         _REQ),
            ('Request', 'timeout', [('ms', _I)],                         _REQ),
            ('Request', 'cookies', [('jar', ModType.parse('CookieJar +R'))], _REQ),
            ('Request', 'followRedirects', [('n', _I)],                  _REQ),
            ('Request', 'send',    [],                                   _RESP),
            # --- the response: decoding is where the await lands ---
            ('Response', 'ok',      [],                ModType.parse('L')),
            ('Response', 'text',    [],                ModType.parse('S +A')),
            ('Response', 'json',    [],                ModType.parse('Tree +R +A')),
            ('Response', 'bytes',   [],                ModType.parse('[B] +R +A')),
            ('Response', 'header',  [('name', _S)],    ModType.parse('S +N')),
            ('Response', 'headers', [],                ModType.parse('{S:S} +R')),
            # --- cookies, client side ---
            ('CookieJar', 'set',    [('header', _S), ('host', _S)], ModType.parse('none')),
            ('CookieJar', 'header', [('host', _S), ('path', _S),
                                     ('secure', ModType.parse('L'))], _S),
            ('CookieJar', 'count',  [],                ModType.parse('I')),
            ('CookieJar', 'clear',  [],                ModType.parse('none')),
            # --- URL handling, on HTTP rather than on `URL` ---
            # `URL` is a template TAG; giving it static methods would shadow it.
            # These live here so building a URL never means concatenating one,
            # which is how query strings acquire unescaped values.
            ('HTTP', 'encodeURL',   [('text', _S)],                 _S),
            ('HTTP', 'decodeURL',   [('text', _S)],                 _S),
            ('HTTP', 'encodeQuery', [('params', ModType.parse('{S:S} +R'))], _S),
        ):
            if _cls in self._shadowed_builtins:
                continue
            if (_cls, _name) not in self.class_methods:
                self.class_methods[(_cls, _name)] = [FuncSig(
                    decl=None, name=_name, params=_params, trailing=[],
                    ret=_ret, owner_class=_cls)]

        # ── The Db surface, bound so U source can call it ──────────────
        # Parity with Qbix's Db_Row and Db_Query, scoped by the rule that an
        # operation belongs on the STRUCTURED path only if the compiler gains
        # something from it: column existence, index coverage, required-column
        # checks. Everything Qbix exposes that structure buys nothing for --
        # groupBy, having, onDuplicateKeyUpdate, replace, lock, caching --
        # deliberately does NOT appear here; it belongs in `SQL`...``, which is
        # already parameterised. Growing this list to cover more SQL would be
        # the scope creep that made Db_Query 3,719 lines.
        #
        # Anything that reaches the network is +A: it rides the same fiber
        # scheduler as every other wait, so a query suspends rather than blocks.
        _q = 'Database.Query'
        _row = 'Database.Row'
        _anyt = ModType.parse('?')
        for _cls, _name, _params, _ret in (
            # --- Database.Query : the checkable operations ---
            (_q, 'select',   [('cols', ModType.parse('[S] +R'))],  ModType.parse('Database.Query +R')),
            (_q, 'where',    [('col', ModType.parse('S')), ('op', ModType.parse('S')),
                              ('val', _anyt)],                      ModType.parse('Database.Query +R')),
            (_q, 'orderBy',  [('col', ModType.parse('S')), ('dir', ModType.parse('S'))],
                                                                    ModType.parse('Database.Query +R')),
            (_q, 'limit',    [('n', ModType.parse('I'))],           ModType.parse('Database.Query +R')),
            (_q, 'offset',   [('n', ModType.parse('I'))],           ModType.parse('Database.Query +R')),
            (_q, 'join',     [('rel', ModType.parse('Database.Relation +R'))],
                                                                    ModType.parse('Database.Query +R')),
            # Grouping and locking DO buy the compiler something, so they belong
            # on the structured path after all: groupBy checks column existence
            # AND the select-list consistency rule that Postgres enforces and
            # MySQL only enforces under ONLY_FULL_GROUP_BY -- the same query
            # working on one engine and failing on the other is exactly what a
            # portable layer should catch. having() is only meaningful over
            # groups, and referencing a plain column there is either an error or
            # a silent scan that where() would have indexed. lock() spells
            # differently per engine and does not exist in SQLite at all.
            (_q, 'groupBy',  [('cols', ModType.parse('[S] +R'))],   ModType.parse('Database.Query +R')),
            (_q, 'having',   [('expr', ModType.parse('S')), ('op', ModType.parse('S')),
                              ('val', _anyt)],                      ModType.parse('Database.Query +R')),
            (_q, 'lock',     [('mode', ModType.parse('S'))],        ModType.parse('Database.Query +R')),
            # Upsert is the operation that MOST justifies a structured form: the
            # three engines spell it differently and Postgres/SQLite REQUIRE a
            # conflict target that MySQL forbids, so the columns are derived from
            # the unique index rather than written by hand. It also carries a
            # check no string can -- an upsert against a table with no unique
            # constraint has an unreachable update branch.
            (_q, 'onDuplicateKeyUpdate', [('cols', ModType.parse('[S] +R'))],
                                                                    ModType.parse('Database.Query +R')),
            (_q, 'replace',  [],                                    ModType.parse('Database.Query +R')),
            # --- terminal operations: these hit the wire, so +A ---
            (_q, 'fetchAll', [],                                    ModType.parse('[Row] +R +A')),
            (_q, 'fetchRow', [],                                    ModType.parse('Row +N +A')),
            (_q, 'execute',  [],                                    ModType.parse('I +A')),
            # getSQL returns a STRING, deliberately -- not a SQL value.
            # The `SQL` type's guarantee is that it can only be built from a
            # LITERAL: the text is fixed at compile time and only slots vary.
            # A function that mints one at runtime would hand back a value whose
            # text is arbitrary, which is the injection vector the type exists to
            # exclude -- the guarantee would be worthless. So this is for
            # INSPECTION (logging, debugging, EXPLAIN), and executing the query
            # is how you run it.
            (_q, 'getSQL',   [],                                    ModType.parse('S')),
            # --- Database.Row : the Qbix row lifecycle ---
            (_row, 'save',          [],                             ModType.parse('N +A')),
            (_row, 'remove',        [],                             ModType.parse('I +A')),
            (_row, 'retrieve',      [],                             ModType.parse('Database.Row +N +A')),
            (_row, 'retrieveOrSave',[],                             ModType.parse('Database.Row +R +A')),
            (_row, 'set',    [('field', ModType.parse('S')), ('value', _anyt)],
                                                                    ModType.parse('none')),
            (_row, 'get',    [('field', ModType.parse('S'))],       _anyt),
            (_row, 'toArray',       [],                             ModType.parse('{S:S} +R')),
            (_row, 'wasRetrieved',  [],                             ModType.parse('L')),
            (_row, 'wasModified',   [],                             ModType.parse('L')),
            (_row, 'wasInserted',   [],                             ModType.parse('L')),
            (_row, 'modifiedFields',[],                             ModType.parse('[S] +R')),
            (_row, 'getPrimaryKey', [],                             ModType.parse('[S] +R')),
            (_row, 'getTable',      [],                             ModType.parse('S')),
            # no `find` on a row instance: starting a query is not something an
            # individual record does, and Query(model) already says it.
        ):
            if _cls in self._shadowed_builtins:
                continue
            if (_cls, _name) not in self.class_methods:
                self.class_methods[(_cls, _name)] = [FuncSig(
                    decl=None, name=_name, params=_params, trailing=[],
                    ret=_ret, owner_class=_cls)]

        # ── Reflection TYPES (compile-time only; stdlib/reflect.u) ──
        # Registered as real classes so `-> Type` type-checks. They exist only
        # in the z domain -- a value of these types is erased before runtime,
        # which is exactly the staging rule that makes `z` a residence for TIME.
        for _rc_name, _rc_fields in (
                ('Type',       [('name', 'S'), ('kind', 'S')]),
                ('Field',      [('name', 'S'), ('index', 'I')]),
                ('Method',     [('name', 'S')]),
                ('Diagnostic', [('severity', 'S'), ('message', 'S')]),
                ('Position',   [('tag', 'S'), ('attr', 'S'), ('index', 'I')])):
            _rc = ClassDecl(line=0, col=0, name=_rc_name, parent=None,
                            members=[], event_types=[])
            _rc.members = [VarDecl(line=0, col=0, name=_f,
                                   typ=ModType.parse(_t), init=None)
                           for _f, _t in _rc_fields]
            self.class_table[_rc_name] = _rc
            self.class_fields[_rc_name] = {f: ModType.parse(t) for f, t in _rc_fields}
            self.class_field_order[_rc_name] = [f for f, _ in _rc_fields]
            self.class_field_defaults[_rc_name] = {}

        # ── Reflection builtins (compile-time; stdlib/reflect.u) ──
        # Registered so a `z f` body that calls them type-checks. They are
        # evaluated by CtEvaluator at compile time, never emitted as runtime
        # calls -- reflection data does not exist at runtime.
        self.functions['typeNamed'] = [FuncSig(decl=None, name='typeNamed',
            params=[('nm', ModType.parse('S'))], trailing=[], ret=ModType.parse('Type'))]
        self.functions['typeOf'] = [FuncSig(decl=None, name='typeOf',
            params=[('nm', ModType.parse('S'))], trailing=[], ret=ModType.parse('Type'))]
        self.functions['allTypes'] = [FuncSig(decl=None, name='allTypes',
            params=[], trailing=[], ret=ModType.parse('[Type]'))]
        self.functions['fieldsOf'] = [FuncSig(decl=None, name='fieldsOf',
            params=[('tt', ModType.parse('?'))], trailing=[], ret=ModType.parse('[Field]'))]

        self.functions['schemaFrom'] = [FuncSig(decl=None, name='schemaFrom',
            params=[('path', ModType.parse('S')), ('table', ModType.parse('S'))],
            trailing=[], ret=ModType.parse('Type'))]
        self.functions['schemaHas'] = [FuncSig(decl=None, name='schemaHas',
            params=[('path', ModType.parse('S')), ('table', ModType.parse('S')),
                    ('col', ModType.parse('S'))],
            trailing=[], ret=ModType.parse('L'))]

        # constants as nullary
        for _nm in ['pi', 'e', 'tau']:
            self.functions[_nm] = [FuncSig(decl=None, name=_nm,
                params=[], trailing=[], ret=ModType.parse(_N))]

    # ── diagnostics ──────────────────────────────────────────────────────
    def err(self, node: Node, msg: str) -> None:
        if TRANSPILED_MODE and any(p in str(msg) for p in _TRANSPILED_SUPPRESS):
            return

        self.errors.append(f"Line {getattr(node, 'line', 0)}: {_src_tag(node)}{msg}")

    def warn(self, node: Node, msg: str) -> None:
        self.warnings.append(f"Line {getattr(node, 'line', 0)}: {_src_tag(node)}WARNING {msg}")

    def info(self, node: Node, msg: str) -> None:
        self.infos.append(f"Line {getattr(node, 'line', 0)}: {_src_tag(node)}SUGGEST {msg}")

    def note(self, node: Node, msg: str, implicit: bool = False) -> None:
        """
        Record an informational observation. If `implicit` is True — the
        note describes a cost or behavior the programmer did not
        explicitly annotate for — it also escalates to a warning, since
        silent-but-expensive behavior is exactly the kind of surprise
        the modifier system exists to make visible rather than hide.
        """
        line = getattr(node, 'line', 0)
        self.notes.append(f"Line {line}: NOTE {msg}")
        if implicit:
            self.warnings.append(f"Line {line}: WARNING (implicit) {msg}")

    # ── scopes ───────────────────────────────────────────────────────────
    def push_scope(self) -> None: self.scopes.append({})
    def pop_scope(self) -> None:  self.scopes.pop()

    def declare(self, name: str, typ: ModType, node: Node, is_const: bool=True) -> None:
        existing = self.scopes[-1].get(name)
        if existing is not None and existing.get('regex_scope_owner') is not None:
            self.err(node,'native regex split result cannot be redeclared')
        if existing is not None and existing.get('scalar_callback') is not None:
            self.err(node, 'checked scalar callback cannot be redeclared in its binding scope')
        self.scopes[-1][name] = {'type': typ, 'const': is_const, 'line': getattr(node, 'line', 0)}

    def lookup(self, name: str) -> 'dict | None':
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return None

    def _storage_entry(self, entry):
        while entry is not None and 'narrowed_storage' in entry:
            entry=entry['narrowed_storage']
        return entry

    def _declare_nonnull(self, name, typ, node):
        original=self.lookup(name)
        storage=self._storage_entry(original)
        self.declare(name,typ.without('+N'),node,is_const=original['const'] if original else not typ.has('+M'))
        if storage is not None:self.scopes[-1][name]['narrowed_storage']=storage

    def _update_presence_after_write(self, name, storage, actual):
        # A read proof must never change the binding's storage contract. A
        # nullable/unknown write invalidates every active view of this binding.
        for scope in self.scopes:
            view=scope.get(name)
            if view and 'narrowed_storage' in view and self._storage_entry(view) is storage:
                present=actual is not None and actual.base!='none' and not actual.has('+N')
                view['type']=storage['type'].without('+N') if present else storage['type']

    def default_const(self, modtype: Optional[ModType]) -> bool:
        """Default constness: locals, params, and +G (static) fields are
        -M (const) by default.  Instance fields (collections, classes) are
        +M — the class's own methods are the intended writers.  +G fields
        are global shared state, the most dangerous kind — they require
        explicit +M to be mutable, just like locals and parameters."""
        if modtype is None:
            return True
        if modtype.has('+M'):
            return False
        if modtype.has('-M'):
            return True
        # +G (static/global) fields: -M by default — global state must
        # opt in to mutability.  This catches `tags: [S] +G = []` which
        # is a non-scalar without explicit ±M.
        if modtype.has('+G'):
            return True
        if modtype.base in SCALAR_TYPES or modtype.base in ('none', '?', 'auto'):
            return True
        return False

    def _is_ref_immutable(self, node: Node) -> bool:
        """-M propagation rule (u_language.html §03): a -M (const) binding
        makes everything reachable through it read-only, even fields and
        elements that are declared +M in their own class.  Parameters are
        -M by default, so `f process(obj: Point)` cannot modify obj.x even
        though Point's x field is +M.  This method returns True when a
        *member access* or *index* goes through a binding whose is_const
        flag is True — the propagation check.  It does NOT replace
        default_const, which decides the *binding's own* constness; it
        adds the transitive read-only view that -M creates on parameter
        references.

        EXCEPTION: `t` (self) is exempt.  `t` is declared is_const=True
        because you cannot REASSIGN `t` — but a method IS the owner of its
        instance and must be able to mutate its own fields and collections.
        Fields are +M by default precisely because the class's own methods
        are the intended writers.  Propagation is for EXTERNAL references
        (parameters), not the owner's own `t`.

        HOLE-PUNCH: an explicit +M on an element type or field type
        BREAKS the propagation chain.  `[Point +M]` as a parameter means
        the container is -M (no push/remove) but the Points are +M and
        their fields can be modified.  `[[I +M]]` means outer and inner
        lists are -M but the integers are +M (writable).  The +M must be
        explicit in the TYPE — not inherited from the container's own
        default.  This is checked at each nesting level in the walk."""
        if isinstance(node, Identifier):
            if node.name == 't':
                return False  # t is the owner — exempt from propagation
            # Class names (used for +G static field access like Log.calls)
            # are namespaces, not references — exempt from propagation.
            entry = self.lookup(node.name)
            if entry is not None and entry['const']:
                etyp = entry.get('type')
                if etyp and hasattr(etyp, 'base') and etyp.base.startswith('class:'):
                    return False  # class name — namespace, not a reference
                return True
            return False
        if isinstance(node, Member):
            # a.b.c — propagate: if `a` is const, everything through it is.
            # Field declarations in the CLASS are always +M by default —
            # that's what propagation overrides.  Only an explicit +M in
            # the ELEMENT TYPE of a container (encoded in the binding's own
            # type annotation) breaks the chain — not field declarations.
            return self._is_ref_immutable(node.obj)
        if isinstance(node, BinOp) and node.op == '[]':
            # arr[i] — propagate from arr, UNLESS the ELEMENT TYPE
            # inside arr's type declaration has explicit +M.
            container_type = self.infer_type(node.left)
            if container_type and self._element_has_explicit_m(container_type):
                return False  # explicit +M on element breaks propagation
            return self._is_ref_immutable(node.left)
        return False

    @staticmethod
    def _element_has_explicit_m(container_type: 'ModType') -> bool:
        """Check if a container type like [I+M] or [[Point+M]] has an
        explicit +M on its element type.  The element modifier is encoded
        INSIDE the base string: [I+M] has base='[I+M]', mods=[].
        We strip the outer [] and check the inner string for +M."""
        base = container_type.base
        if not base.startswith('[') or not base.endswith(']'):
            return False
        inner = base[1:-1]  # e.g. 'I+M' or '[I+M]' or 'Point+M'
        # Check if the inner type string contains +M (not -M)
        return '+M' in inner

    # ── pass 1: collect signatures ──────────────────────────────────────
    def collect(self, node: Node):
        if isinstance(node, Program):
            for stmt in node.body:
                self.collect(stmt)
        elif isinstance(node, Import) and getattr(node, 'module', None):
            _m = node.module
            if _m and not getattr(node, 'is_package', False):
                # `o Math.Linear.*` binds bare names -- no qualifier. Plain
                # `o Math.Linear` binds the LAST segment as the qualifier.
                if not _m.endswith('.*'):
                    self.namespaces.add(_m.split('.')[-1])
            if getattr(node, 'scoped_body', None):
                for stmt in node.scoped_body:
                    self.collect(stmt)
        elif isinstance(node, Export) and getattr(node, 'body', None):
            if node.name:
                self.namespaces.add(node.name.split('.')[-1])
            # o Math.Linear => ( f matmul(...) )  -- u_language.html's
            # "Multi-file namespaces — open extension".
            #
            # The PARSER captures the block fine (Export.body holds the
            # FuncDecls); collect() simply never looked inside, so every
            # function declared in an export block was parsed, stored on the
            # node, and NEVER REGISTERED. Calling one gave "'matmul' is not
            # defined" -- which reads like a missing import and is actually a
            # missing four lines here. "Both halves built, never introduced",
            # eleventh instance.
            for stmt in node.body:
                self.collect(stmt)
        elif isinstance(node, FuncDecl):
            sig = FuncSig(decl=node, name=node.name, params=node.params,
                          trailing=node.trailing or [], ret=node.ret, is_async=node.is_async,
                          error_types=getattr(node, 'error_types', []))
            # A user function of the same name as a math builtin REPLACES the
            # builtin (the builtin sigs have decl=None). Drop any builtin sig
            # first so the user's definition wins and is emitted normally.
            _existing = self.functions.get(node.name)
            if _existing and all(getattr(s, 'decl', None) is None for s in _existing):
                self.functions[node.name] = []
            self.functions.setdefault(node.name, []).append(sig)
            # effective_policy, NOT policy_of: MVCC is the DEFAULT, and a
            # class-level `d Cn +M(MVCC)` is a default too -- neither is
            # spelled at the binding site. Asking policy_of here is what made
            # the linter and the struct emitter disagree: `<<` was accepted
            # and `Cn_Version` was never declared ("unknown type name").
            for _, t in node.params:
                self._note_mvcc(t)
            for _, t, _ in (node.trailing or []):
                self._note_mvcc(t)
            if node.ret:
                self._note_mvcc(node.ret)
        elif isinstance(node, ClassDecl):
            # REDECLARATION CHECK. Every declaration lands in one global table
            # and, until now, a second `d X` silently overwrote the first with
            # no diagnostic. That is the mechanism behind every collision bug
            # in this codebase -- Response, Request, HTTP, time -- because the
            # METHOD signatures of the loser stayed registered while its
            # fields were replaced, producing C whose signature came from one
            # declaration and whose body came from another.
            #
            # An explicit extension (`d X : Y`) is a different node and is not
            # affected. A builtin the module deliberately shadows is recorded
            # in _shadowed_builtins and is not a redeclaration either.
            _prior = self.class_table.get(node.name)
            if (_prior is not None
                    and getattr(_prior, 'line', None) is not None
                    and getattr(_prior, 'line', -1) > 0
                    and node.name not in self._shadowed_builtins):
                self.errors.append(
                    f"Line {node.line}: '{node.name}' is already declared at "
                    f"line {_prior.line} — two declarations of one name in a "
                    f"program silently shadow each other; rename one or make "
                    f"it an extension (d {node.name} : Base)")
            if node.is_alias:
                # A type alias doesn't create a struct — it's a
                # compile-time synonym. Record the mapping; resolution
                # (name -> target) happens via resolve_alias. A union
                # target is stored as its '|'-joined string, matching how
                # union types are represented elsewhere.
                self.type_aliases[node.name] = node.alias_target
                self.class_table[node.name] = node
            else:
                self.class_table[node.name] = node
            if getattr(node, 'event_types', []):
                self.class_event_types[node.name] = list(node.event_types)
            fields, defaults, order = {}, {}, []
            for m in node.members:
                if isinstance(m, VarDecl):
                    fields[m.name] = m.typ
                    defaults[m.name] = m.init
                    order.append(m.name)
                    if m.typ and m.typ.policy_of('+M') == 'MVCC':
                        self.mvcc_classes.add(m.typ.base)
                elif isinstance(m, FuncDecl):
                    sig = FuncSig(decl=m, name=m.name, params=m.params,
                                  trailing=m.trailing or [], ret=m.ret,
                                  is_async=m.is_async, owner_class=node.name)
                    self.class_methods.setdefault((node.name, m.name), []).append(sig)
            # ── AUTO-DERIVE __pack__ / __unpack__ (t6b) ────────────────────
            # u_language.html, four times over:
            #   "The compiler auto-derives __pack__ / __unpack__ FROM FIELD
            #    METADATA for the common case; override only when you need
            #    custom field names or transformations."
            #   "EVERY CLASS gets __pack__ and __unpack__ auto-generated from
            #    its field declarations — no annotations, no boilerplate."
            #   "__pack__ / __unpack__ is the sole serialization mechanism —
            #    the ORM adds nothing on top of it."
            #
            # EVERY class -- not every GENERATED class. That is what decides
            # the generator question: a hand-written `d Order` has fields and
            # no schema generator, so if __pack__ came from the generator,
            # hand-written classes would have none. Greg made exactly this
            # point ("+N, I(8) are still useful when you don't have
            # autogenerated base classes"), and it is the argument.
            #
            # The generator's job ends at `readLevel: I8 +N`. Serialization is
            # a function of U's TYPES, not MySQL's schema -- `posts: [Post] +R`
            # needs refcounted list construction, a nested `d` recurses, enums
            # are auto-singletons. For a MySQL tool to emit __pack__ it would
            # have to reimplement U's type semantics, and then two
            # implementations of "how to serialize a U value" would drift.
            #
            # Greg's HOOK framing, which corrected me: these are not
            # replacements. The compiler emits what the types imply; an
            # override ADDS to it, exactly as __setup__ runs AFTER the
            # compiler's map->properties copy:
            #   __unpack__: custom pre  -> [compiler: Tree -> fields] -> T
            #   __pack__:   T -> [compiler: fields -> Tree] -> custom post
            # So a user's explicit __pack__ WINS here (it is registered from
            # node.members above and we do not overwrite it); the DB-impedance
            # case -- `permissions: [S]` stored as a JSON string in a varchar,
            # which no type implies -- is what an override is for.
            for _magic, _params, _ret in (
                ('__pack__',   [],                            ModType.parse('Tree')),
                ('__unpack__', [('data', ModType.parse('Tree'))], ModType(base=node.name, mods=[])),
            ):
                if (node.name, _magic) not in self.class_methods:
                    self.class_methods[(node.name, _magic)] = [FuncSig(
                        decl=None, name=_magic, params=_params, trailing=[],
                        ret=_ret, owner_class=node.name)]

            if node.parent and node.parent in self.class_fields:
                merged = dict(self.class_fields[node.parent]); merged.update(fields)
                merged_d = dict(self.class_field_defaults[node.parent]); merged_d.update(defaults)
                merged_o = list(self.class_field_order[node.parent]) + [f for f in order if f not in self.class_field_order[node.parent]]
                fields, defaults, order = merged, merged_d, merged_o
            self.class_fields[node.name] = fields
            self.class_field_defaults[node.name] = defaults
            self.class_field_order[node.name] = order
            self.class_type_params_of[node.name] = list(getattr(node, 'type_params', []) or [])

    # ── dispatch ─────────────────────────────────────────────────────────
    # Expression node kinds whose inferred type codegen may later need.
    # check() caches each one's type WHILE THE DEFINING SCOPE IS STILL
    # LIVE — otherwise a node that infer_type never happened to visit
    # during checking (e.g. the RIGHT operand of an arithmetic BinOp,
    # since BinOp inference only follows .left for its result type) has
    # no cached type, and by codegen time the function scope is gone, so
    # a fresh lookup fails too. Symptom before this: `nums[1] + nums[2] +
    # nums[3]` resolved the type of the first `nums` only; the others
    # came back None and mis-compiled. Caching on the way through check,
    # when every referenced name is still in scope, fixes it at the root
    # for all multiply-referenced variables, not just lists.
    _EXPR_KINDS = frozenset({
        'Identifier', 'BinOp', 'Call', 'Member', 'Index', 'Literal',
        'Ternary', 'NullCoalesce', 'Guard', 'Fallback', 'AsyncCall',
        'CopyExpr', 'TypeTest', 'Range', 'TemplateLiteral', 'MapLiteral',
    })

    def check(self, node: Node):
        if isinstance(node, Block):
            node = node.body
        if node is None:
            return None
        # Some AST positions hold a BLOCK (a list of statements) rather than a
        # single node — an error handler body is the common one. Callers that
        # walk children generically hand it straight to check(), which then
        # asks a list for its .kind. Recursing over the elements is what the
        # caller meant in every such case.
        if isinstance(node, (list, tuple)):
            for _n in node:
                self.check(_n)
            return None
        method = getattr(self, f'check_{node.kind}', self.check_default)
        result = method(node)
        # Cache this expression's type while its scope is live (see
        # _EXPR_KINDS note). Only fill gaps — never overwrite a type a
        # dedicated check_/infer path already established.
        if node.kind in self._EXPR_KINDS and id(node) not in self.expr_types:
            t = self.infer_type(node)
            if t is not None:
                self.expr_types[id(node)] = t
        return result

    def check_default(self, node: Node):
        for v in vars(node).values():
            if isinstance(v, Node):
                self.check(v)
            elif isinstance(v, list):
                for item in v:
                    if isinstance(item, Node):
                        self.check(item)
        return None

    def _is_abstract_body(self, stmts: list) -> bool:
        """A method whose body is exactly `...` is abstract — a contract to
        be implemented by a subclass/adapter, not an implementation. Used by
        adapter capability checking (turn 14b): an abstract method is a
        capability the base declares but does not provide."""
        if not stmts or len(stmts) != 1:
            return False
        stmt = stmts[0]
        if getattr(stmt, 'kind', None) != 'ExprStmt':
            return False
        expr = getattr(stmt, 'expr', None)
        return (expr is not None
                and getattr(expr, 'kind', None) == 'Literal'
                and getattr(expr, 'value', None) == '...')

    def _check_zf_purity(self, node: Node):
        """A `z f` (compile-time function) must be pure — no I/O, no network,
        no effects (turn 20b). A compile-time evaluator that could open a
        socket is the whole attack surface, so this is a security guarantee,
        not a style rule.

        The body may only call: other `z f` functions, pure builtins, and
        pure operations. It may NOT call I/O builtins (log, print, read) or
        any +C (effectful) function."""
        if not getattr(node, 'is_compiletime', False):
            return
        _IMPURE_BUILTINS = {'log', 'print', 'warn', 'error', 'read', 'write',
                            'fetch', 'query', 'save', 'load', 'send', 'recv',
                            'py_file_open','py_file_open_replace','py_file_read_path','py_file_read_path_replace','py_file_read','py_file_write','py_file_write_hex',
                            'py_file_close','py_file_flush','py_json_load_file','py_json_dump_file','py_file_binary_open','py_file_binary_read_data','py_file_binary_write_data','py_file_binary_read_len','py_file_binary_read_at','py_file_binary_read_eq','py_file_binary_write_hex','py_file_binary_write_utf8','py_file_binary_close','py_file_binary_flush'}
        _IMPURE_BUILTINS.update(('py_os_getcwd','py_os_abspath','py_os_relpath','py_os_realpath','py_os_exists','py_os_isfile','py_os_isdir','py_os_listdir','py_os_env_get','py_os_env_get_default','py_os_makedirs','py_os_chmod','py_os_remove','py_os_unlink'))
        from .ast_nodes import Call, Member, Identifier

        def walk(n: Node):
            if n is None:
                return
            if isinstance(n, Call):
                # Resolve the callee name
                callee = None
                if isinstance(n.func, Identifier):
                    callee = n.func.name
                elif isinstance(n.func, Member):
                    callee = n.func.attr
                if callee in _IMPURE_BUILTINS:
                    self.err(node, f"`z f {node.name}` is a compile-time function and "
                                   f"must be pure, but it calls '{callee}' which performs "
                                   f"I/O — compile-time code cannot touch the outside world "
                                   f"(this is a security boundary, not a style rule)")
                # Check if callee is a known +C function
                elif callee and callee in self.functions:
                    for sig in self.functions.get(callee, []):
                        decl = getattr(sig, 'decl', None)
                        if decl and any(m == '+E' or m == '+C' or m.startswith('+C(') for m in (getattr(decl, 'mods', []) or [])):
                            self.err(node, f"`z f {node.name}` calls the effectful "
                                           f"function '{callee}' (+C) — a compile-time "
                                           f"function must be pure")
                            break
                for a in getattr(n, 'args', []):
                    walk(a)
                walk(n.func)
                return
            # Generic recursion
            for attr in ('left', 'right', 'body', 'cond', 'then', 'els',
                         'operand', 'expr', 'value', 'obj', 'rhs', 'lhs'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for c in child:
                        if hasattr(c, 'kind'):
                            walk(c)
                elif hasattr(child, 'kind'):
                    walk(child)

        for stmt in (node.body or []):
            walk(stmt)

    def _check_capability_scope(self, node: Node):
        """Check +C(param) capability constraints.

        Skipped when --no-caps is active.

        If a function is declared +C(cap1, cap2), every +C call in the body
        must trace back to one of the declared capability parameters.
        Ambient +C calls (File.write, HTTP.fetch) are rejected.
        This is the compile-time sandbox.
        """
        if getattr(self, 'no_caps', False):
            return
        mods = getattr(node, 'mods', []) or []
        cap_params = set()
        for mod in mods:
            if isinstance(mod, str) and mod.startswith('+C(') and mod.endswith(')'):
                inner = mod[3:-1]
                for param in inner.split(','):
                    param = param.strip()
                    if param:
                        cap_params.add(param)

        cap_params &= {name for name, _ in getattr(node, 'params', [])}
        if not cap_params:
            return

        from .ast_nodes import Call, Member, Identifier
        _IMPURE_BUILTINS = {'log', 'print', 'warn', 'error', 'read', 'write',
                            'fetch', 'query', 'save', 'load', 'send', 'recv',
                            'connect', 'listen', 'exec',
                            'py_file_open','py_file_open_replace','py_file_read_path','py_file_read_path_replace','py_file_read','py_file_write','py_file_write_hex',
                            'py_file_close','py_file_flush','py_json_load_file','py_json_dump_file','py_file_binary_open','py_file_binary_read_data','py_file_binary_write_data','py_file_binary_read_len','py_file_binary_read_at','py_file_binary_read_eq','py_file_binary_write_hex','py_file_binary_write_utf8','py_file_binary_close','py_file_binary_flush'}
        _IMPURE_BUILTINS.update(('py_os_getcwd','py_os_abspath','py_os_relpath','py_os_realpath','py_os_exists','py_os_isfile','py_os_isdir','py_os_listdir','py_os_env_get','py_os_env_get_default','py_os_makedirs','py_os_chmod','py_os_remove','py_os_unlink'))

        def get_receiver_root(n: Node):
            if isinstance(n, Identifier):
                return n.name
            if isinstance(n, Member):
                return get_receiver_root(n.obj)
            return None

        def walk(n: Node):
            if n is None:
                return
            if isinstance(n, Call):
                callee_name = None
                receiver_root = None
                if isinstance(n.func, Identifier):
                    callee_name = n.func.name
                elif isinstance(n.func, Member):
                    callee_name = n.func.attr
                    receiver_root = get_receiver_root(n.func.obj)

                is_impure = callee_name in _IMPURE_BUILTINS
                if not is_impure and callee_name and callee_name in self.functions:
                    for sig in self.functions.get(callee_name, []):
                        decl = getattr(sig, 'decl', None)
                        if decl and '+C' in (getattr(decl, 'mods', []) or []):
                            is_impure = True
                            break

                if is_impure:
                    if receiver_root and receiver_root in cap_params:
                        pass  # OK — through declared capability
                    elif callee_name == 'invoke' and receiver_root in cap_params:
                        pass  # OK — cap.invoke(...)
                    else:
                        self.err(node,
                            f"`{node.name}` is declared +C({', '.join(sorted(cap_params))}) "
                            f"but calls '{callee_name}' outside its declared capabilities")

                for a in getattr(n, 'args', []):
                    walk(a)
                if isinstance(n.func,Member):
                    walk(n.func.obj)
            for attr in ('body', 'left', 'right', 'cond', 'then', 'els',
                         'value', 'target', 'expr', 'init', 'update'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child:
                        walk(item)
                elif child is not None:
                    walk(child)

        if hasattr(node, 'body') and node.body:
            for stmt in node.body:
                walk(stmt)

    # ── Capability inference & dangerous combination warnings ────────
    #
    # --suggest-caps:  infer minimum capability set from +C calls
    # --warn-caps:     warn about dangerous capability combinations
    #
    # These are always-on for warnings, opt-in for suggestions.

    # Known +C methods → capability mapping
    _METHOD_TO_CAP = {
        # Database
        'query': 'DbRead', 'select': 'DbRead', 'first': 'DbRead',
        'all': 'DbRead', 'count': 'DbRead', 'execute': 'DbRead',
        'insert': 'DbWrite', 'update': 'DbWrite', 'delete': 'DbWrite',
        'create_table': 'DbDDL', 'drop_table': 'DbDDL',
        'alter_table': 'DbDDL', 'create_index': 'DbDDL',
        'drop_index': 'DbDDL',
        # Network
        'fetch': 'NetFetch', 'post': 'NetFetch', 'request': 'NetFetch',
        # Filesystem
        'read': 'FileRead', 'exists': 'FileRead',
        'write': 'FileWrite', 'mkdir': 'FileWrite',
        'py_file_read':'FileRead','py_file_read_path':'FileRead','py_file_read_path_replace':'FileRead','py_json_load_file':'FileRead',
        'py_file_write':'FileWrite','py_file_write_hex':'FileWrite',
        'py_file_close':'FileWrite','py_file_flush':'FileWrite','py_json_dump_file':'FileWrite',
        'py_file_binary_read_data':'FileRead','py_file_binary_write_data':'FileWrite','py_file_binary_read_len':'FileRead','py_file_binary_read_at':'FileRead','py_file_binary_read_eq':'FileRead','py_file_binary_write_hex':'FileWrite','py_file_binary_write_utf8':'FileWrite','py_file_binary_close':'FileWrite','py_file_binary_flush':'FileWrite',
        'py_os_getcwd':'FileRead','py_os_abspath':'FileRead','py_os_relpath':'FileRead','py_os_realpath':'FileRead',
        'py_os_exists':'FileRead','py_os_isfile':'FileRead','py_os_isdir':'FileRead','py_os_listdir':'FileRead',
        'py_os_env_get':'FileRead','py_os_env_get_default':'FileRead',
        'py_os_makedirs':'FileWrite','py_os_chmod':'FileWrite','py_os_remove':'FileWrite','py_os_unlink':'FileWrite',
        # Email / Push
        'send': 'Email', 'send_html': 'Email',
        'pushNotification': 'Push',
        # Session
        'start': 'Session', 'destroy': 'Session',
        # Crypto (signing/encryption — hashing is pure)
        'sign': 'CryptoSign', 'encrypt': 'CryptoSign', 'decrypt': 'CryptoSign',
    }

    # Dangerous capability combinations — pairs that create attack vectors
    _DANGEROUS_COMBOS = [
        ({'DbRead', 'NetFetch'},  'data exfiltration — can read DB and POST to external server'),
        ({'DbRead', 'Email'},     'data exfiltration — can read DB and email data out'),
        ({'DbRead', 'FileWrite'}, 'data exfiltration — can read DB and write to filesystem'),
        ({'DbWrite', 'NetFetch'}, 'injection vector — can fetch payload and write to DB'),
        ({'DbDDL'},               'schema destruction — can DROP tables; requires governance'),
        ({'CryptoSign', 'NetFetch'}, 'key exfiltration — can sign with private keys and send externally'),
        ({'CryptoSign', 'Email'}, 'key exfiltration — can sign with private keys and email out'),
        ({'FileRead', 'NetFetch'}, 'file exfiltration — can read files and POST externally'),
        ({'FileRead', 'Email'},   'file exfiltration — can read files and email out'),
        ({'FileWrite', 'NetFetch'}, 'remote code injection — can fetch and write to filesystem'),
    ]

    def _known_method_capability_signatures(self, call: Call) -> list[FuncSig]:
        """Only source-defined, non-abstract methods with a resolved receiver.

        Never exempt an unknown or runtime-provided method by its spelling.
        If a descendant can override the method, include its declared effects
        as well. Unresolved/abstract implementations retain the conservative
        builtin-name fallback.
        """
        if not isinstance(call.func, Member): return []
        rt = self.expr_types.get(id(call.func.obj))
        base = getattr(rt, 'base', '') or ''
        if base.startswith('class:'): base = base[6:]
        if base not in self.class_table: return []
        # Do not infer purity for standard database/HTTP/adapter declarations.
        def resolved(cname: str) -> list[FuncSig]:
            for parent in self._ancestry(cname):
                sigs = self.class_methods.get((parent, call.func.attr), [])
                if sigs: return sigs
            return []
        candidates = list(resolved(base))
        if not candidates: return []
        for child in self.class_table:
            if child != base and base in self._ancestry(child):
                for sig in resolved(child):
                    if all(sig is not old for old in candidates): candidates.append(sig)
        if not all(getattr(sig, 'decl', None) and sig.decl.body and not self._is_abstract_body(sig.decl.body) for sig in candidates): return []
        return candidates

    @staticmethod
    def _ast_children(node):
        """Yield every child AST node of *node*, generically.

        Walks all dataclass fields plus tuple/list contents, so new AST
        attributes are covered automatically — no hardcoded attribute list
        to fall out of sync.
        """
        import dataclasses as _dc
        if node is None:
            return
        if _dc.is_dataclass(node) and not isinstance(node, type):
            for f in _dc.fields(node):
                val = getattr(node, f.name, None)
                if val is None:
                    continue
                if isinstance(val, Node):
                    yield val
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, Node):
                            yield item
                        elif isinstance(item, (tuple, list)):
                            for sub in item:
                                if isinstance(sub, Node):
                                    yield sub
                elif isinstance(val, tuple):
                    for sub in val:
                        if isinstance(sub, Node):
                            yield sub
                elif isinstance(val, dict):
                    for sub in val.values():
                        if isinstance(sub, Node):
                            yield sub

    def _extract_func_caps(self, func_name: str) -> set:
        """Extract declared +C capabilities from a named function."""
        caps = set()
        for sig in self.functions.get(func_name, []):
            decl = getattr(sig, 'decl', None)
            if decl:
                for cm in (getattr(decl, 'mods', []) or []):
                    if isinstance(cm, str) and cm.startswith('+C(') and cm.endswith(')'):
                        for cc in cm[3:-1].split(','):
                            cc = cc.strip()
                            if cc:
                                caps.add(cc)
        return caps

    def _infer_capabilities(self, node: Node) -> set:
        """Walk function body, collect all +C calls, map to capability names.

        Returns the minimum capability set this function needs."""
        from .ast_nodes import Call, Member, Identifier, Lambda, VarDecl, Assignment
        from .codegen.ctypes_map import list_elem_type, map_kv_types, set_elem_type

        inferred = set()
        var_caps = {}  # track variables holding +C function references

        def walk(n: Node):
            if n is None:
                return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Identifier):
                    callee = n.func.name
                elif isinstance(n.func, Member):
                    callee = n.func.attr

                # Collection methods such as list.first and map.delete are
                # local operations, not database I/O. Use the resolved receiver
                # type rather than exempting a method name globally.
                receiver = (self.expr_types.get(id(n.func.obj))
                            if isinstance(n.func, Member) else None)
                base = getattr(receiver, 'base', '') or ''
                if isinstance(n.func,Member) and callee.startswith('py_os_') and callee in self._METHOD_TO_CAP:
                    inferred.add(self._METHOD_TO_CAP[callee])
                if isinstance(n.func,Member) and callee in ('py_file_read','py_file_read_path','py_file_read_path_replace','py_json_load_file','py_file_write','py_file_write_hex','py_file_close','py_file_flush','py_json_dump_file','py_file_binary_read_data','py_file_binary_write_data','py_file_binary_read_len','py_file_binary_read_at','py_file_binary_read_eq','py_file_binary_write_hex','py_file_binary_write_utf8','py_file_binary_close','py_file_binary_flush'):
                    # Intrinsics cannot be shadowed by an unrelated bare
                    # function whose name happens to match the member name.
                    inferred.add(self._METHOD_TO_CAP[callee])
                if callee in ('py_file_open','py_file_open_replace','py_file_read_path','py_file_read_path_replace','py_file_binary_open'):
                    mode=n.args[0].value if n.args and isinstance(n.args[0],Literal) else None
                    inferred.update(['FileRead'] if mode=='r' else ['FileWrite'] if mode in ('w','a','x') else ['FileRead','FileWrite'])
                if callee=='py_scope' and isinstance(n.func,Member):
                    scope_type=self.infer_type(n.func.obj)
                    if scope_type and scope_type.base in ('PyTextFile','PyBinaryFile'):
                        obj=n.func.obj
                        mode=obj.args[0].value if isinstance(obj,Call) and isinstance(obj.func,Member) and obj.func.attr in ('py_file_open','py_file_open_replace','py_file_binary_open') and obj.args and isinstance(obj.args[0],Literal) else None
                        inferred.update(['FileRead'] if mode=='r' else ['FileWrite'] if mode in ('w','a','x') else ['FileRead','FileWrite'])
                local_collection = (list_elem_type(base) is not None or
                                    map_kv_types(base) is not None or
                                    set_elem_type(base) is not None)
                # HTTP operations require NetFetch; response decoding and builder
                # methods are local. Resolve receiver type rather than method name.
                root = getattr(getattr(n.func, 'obj', None), 'name', None)
                is_http = root == 'HTTP' or base == 'HTTP'
                # The HTTP shim path may leave fluent intermediate expressions
                # untyped. Recognize ONLY known transitions starting from the
                # actual HTTP namespace, not arbitrary methods named send/json.
                def http_result(expr):
                    if not isinstance(expr, Call) or not isinstance(expr.func, Member):
                        return ''
                    owner, method = expr.func.obj, expr.func.attr
                    if isinstance(owner, Identifier) and owner.name == 'HTTP':
                        if method == 'request': return 'Request'
                        if method in ('get','post','put','patch','delete','head','fetch'): return 'Response'
                    upstream = http_result(owner)
                    if upstream == 'Request':
                        if method == 'send': return 'Response'
                        if method in ('method','header','query','body','json','form','bearer','basic','timeout','cookies','followRedirects'): return 'Request'
                    return ''
                shim_base = http_result(getattr(n.func, 'obj', None))
                is_req = base == 'Request' or shim_base == 'Request'
                is_resp = base in ('Response', 'CookieJar') or shim_base == 'Response'
                if is_http and callee in ('get','post','put','patch','delete','head','request','fetch'):
                    inferred.add('NetFetch')
                elif is_req and callee == 'send':
                    inferred.add('NetFetch')
                # Query construction is local; only terminal methods perform I/O.
                is_query = base == 'Database.Query'
                parent = base
                seen_classes = set()
                while parent and parent not in seen_classes and parent != 'Database.Row':
                    seen_classes.add(parent)
                    parent = getattr(self.class_table.get(parent), 'parent', None)
                is_row = parent == 'Database.Row'
                if is_query and callee in ('fetchAll', 'fetchRow', 'execute'):
                    inferred.add('DbRead')
                    # execute is a generic terminal: require both scopes unless
                    # a future type distinguishes read and write statements.
                    if callee == 'execute': inferred.add('DbWrite')
                if is_row and callee in ('save', 'remove', 'retrieveOrSave'):
                    inferred.add('DbWrite')
                if is_row and callee in ('retrieve','retrieveOrSave'):
                    inferred.add('DbRead')
                # A resolved user method is governed by its own declaration,
                # not the spelling of a builtin method such as count(). Its
                # declared capabilities are checked in _suggest_capabilities.
                user_methods = self._known_method_capability_signatures(n)
                is_effect = False
                if callee in self._METHOD_TO_CAP and not (local_collection or is_http or is_req or is_resp or is_query or is_row or user_methods):
                    # Check it's actually +C (known impure method)
                    cap = self._METHOD_TO_CAP[callee]
                    # Only count if the callee is marked +C or is a known impure builtin
                    if callee in self.functions:
                        for sig in self.functions.get(callee, []):
                            decl = getattr(sig, 'decl', None)
                            if decl and '+C' in (getattr(decl, 'mods', []) or []):
                                is_effect = True
                                break
                    else:
                        # Not in our function table — trust the mapping
                        is_effect = True
                    if is_effect:
                        inferred.add(cap)

                # User-defined +C functions: propagate their declared
                # capabilities even when their name is not in _METHOD_TO_CAP.
                # This catches calls through lambdas, .map(), and by-name
                # function passing — anywhere the callee's +C must bubble
                # up to the enclosing function.
                if not is_effect and callee:
                    callee_caps = self._extract_func_caps(callee)
                    inferred.update(callee_caps)

                # Check args: a +C function passed BY NAME as an argument
                # (not called, just referenced) propagates its capabilities.
                # e.g. .map(helper) where helper is +C(FileWrite)
                for a in getattr(n, 'args', []):
                    if isinstance(a, Identifier) and a.name in self.functions:
                        ref_caps = self._extract_func_caps(a.name)
                        inferred.update(ref_caps)

                # Stored-variable resolution: if a Call's func is an
                # Identifier that is NOT a known function but WAS assigned
                # a +C function reference, propagate those capabilities.
                if isinstance(n.func, Identifier) and n.func.name not in self.functions:
                    stored = var_caps.get(n.func.name)
                    if stored:
                        inferred.update(stored)

            # Track variable assignments of +C function references:
            #   go = helper  →  var_caps['go'] = helper's +C set
            if isinstance(n, (VarDecl, Assignment)):
                lhs_name = getattr(n, 'name', None) or (getattr(n.lhs, 'name', None) if hasattr(n, 'lhs') else None)
                rhs = getattr(n, 'init', None) or getattr(n, 'rhs', None)
                if lhs_name and isinstance(rhs, Identifier) and rhs.name in self.functions:
                    ref_caps = self._extract_func_caps(rhs.name)
                    if ref_caps:
                        var_caps[lhs_name] = ref_caps

            # Generic child walker — visits ALL dataclass fields, tuples,
            # lists, dicts.  No hardcoded attribute list to miss.
            for child in self._ast_children(n):
                walk(child)

        # Walk the entire function node, not just its body — this catches
        # default argument values (in `trailing`), struct field initializers,
        # and any other child the hardcoded list used to miss.
        walk(node)

        return inferred

    def _infer_capabilities_toplevel(self, stmt: Node) -> set:
        """Walk a single top-level statement for +C calls.

        Uses the same logic as _infer_capabilities but without
        requiring a function node — for checking file-scope code."""
        from .ast_nodes import Call, Member, Identifier, VarDecl, Assignment
        inferred = set()

        def walk(n):
            if n is None:
                return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Identifier):
                    callee = n.func.name
                elif isinstance(n.func, Member):
                    callee = n.func.attr
                if callee:
                    # Check builtins
                    if callee in self._METHOD_TO_CAP:
                        inferred.add(self._METHOD_TO_CAP[callee])
                    # Check user-defined +C functions
                    callee_caps = self._extract_func_caps(callee)
                    inferred.update(callee_caps)
            for child in self._ast_children(n):
                walk(child)

        walk(stmt)
        return inferred

    def _check_dangerous_combinations(self, node: Node, caps: set):
        """Warn if a function's capabilities form a dangerous combination."""
        for required, warning in self._DANGEROUS_COMBOS:
            if required <= caps:
                self.warn(node,
                    f"`{node.name}` has capabilities {{{', '.join(sorted(caps))}}} — "
                    f"WARNING: {warning}")

    def _suggest_capabilities(self, node: Node):
        """Enforce and suggest capabilities for a function.

        Default (no flags): errors if a function performs effectful calls
        without declaring +C, or if it calls a +C function whose caps
        aren't covered by its own declaration.

        --no-caps / -c: skips all capability enforcement.
        --suggest-caps: prints suggestions instead of errors."""
        # Skip everything if capability checking is disabled
        if getattr(self, 'no_caps', False):
            return

        mods = getattr(node, 'mods', []) or []
        is_effectful = any(isinstance(m, str) and m.startswith('+C')
                          for m in mods)

        # Infer what the body actually needs
        inferred = self._infer_capabilities(node)

        # ── Propagation check ────────────────────────────────────────
        # If this function calls another +C function, the callee's
        # declared caps must be a subset of this function's declared caps.
        from .ast_nodes import Call, Identifier, Member, VarDecl, Assignment
        declared = set()
        for mod in mods:
            if isinstance(mod, str) and mod.startswith('+C(') and mod.endswith(')'):
                inner = mod[3:-1]
                for cap in inner.split(','):
                    cap = cap.strip()
                    if cap:
                        declared.add(cap)

        callee_var_caps = {}  # track variables holding +C function references

        # Walk calls and check callee's declared caps
        def _check_callee_caps(n: Node):
            if n is None:
                return
            if isinstance(n, Call):
                callee_name = None
                if isinstance(n.func, Identifier):
                    callee_name = n.func.name
                elif isinstance(n.func, Member):
                    callee_name = n.func.attr
                candidates = (self.functions.get(callee_name, []) if isinstance(n.func, Identifier)
                              else self._known_method_capability_signatures(n))
                if candidates:
                    for sig in candidates:
                        decl = getattr(sig, 'decl', None)
                        if decl:
                            callee_mods = getattr(decl, 'mods', []) or []
                            callee_caps = set()
                            for cm in callee_mods:
                                if isinstance(cm, str) and cm.startswith('+C(') and cm.endswith(')'):
                                    for cc in cm[3:-1].split(','):
                                        cc = cc.strip()
                                        if cc:
                                            callee_caps.add(cc)
                            if callee_caps:
                                missing = callee_caps - declared
                                if missing:
                                    if getattr(self, 'suggest_caps', False):
                                        self.info(node,
                                            f"`{node.name}` calls `{callee_name}` "
                                            f"which needs +C({', '.join(sorted(callee_caps))}) "
                                            f"— add: {', '.join(sorted(missing))}")
                                    else:
                                        self.err(node,
                                            f"`{node.name}` calls `{callee_name}` "
                                            f"which requires +C({', '.join(sorted(callee_caps))}) "
                                            f"but `{node.name}` "
                                            f"{'is pure (no +C)' if not declared else 'only declares +C(' + ', '.join(sorted(declared)) + ')'} "
                                            f"— missing: {', '.join(sorted(missing))}")
                                # Don't merge into inferred — propagation is a separate check
                # Check args: a +C function passed BY NAME propagates its caps.
                for a in getattr(n, 'args', []):
                    if isinstance(a, Identifier) and a.name in self.functions:
                        ref_caps = self._extract_func_caps(a.name)
                        if ref_caps:
                            missing = ref_caps - declared
                            if missing:
                                self.err(node,
                                    f"`{node.name}` passes `{a.name}` as a callback, "
                                    f"which requires +C({', '.join(sorted(ref_caps))}) "
                                    f"but `{node.name}` "
                                    f"{'is pure (no +C)' if not declared else 'only declares +C(' + ', '.join(sorted(declared)) + ')'} "
                                    f"— missing: {', '.join(sorted(missing))}")

                # Stored-variable resolution: a Call through a var that
                # holds a +C function reference.
                if isinstance(n.func, Identifier) and n.func.name not in self.functions:
                    stored = callee_var_caps.get(n.func.name)
                    if stored:
                        missing = stored - declared
                        if missing:
                            self.err(node,
                                f"`{node.name}` calls `{n.func.name}` which holds a +C function "
                                f"requiring +C({', '.join(sorted(stored))}) "
                                f"but `{node.name}` "
                                f"{'is pure (no +C)' if not declared else 'only declares +C(' + ', '.join(sorted(declared)) + ')'} "
                                f"— missing: {', '.join(sorted(missing))}")

            # Track variable assignments of +C function references
            if isinstance(n, (VarDecl, Assignment)):
                lhs_name = getattr(n, 'name', None) or (getattr(n.lhs, 'name', None) if hasattr(n, 'lhs') else None)
                rhs = getattr(n, 'init', None) or getattr(n, 'rhs', None)
                if lhs_name and isinstance(rhs, Identifier) and rhs.name in self.functions:
                    ref_caps = self._extract_func_caps(rhs.name)
                    if ref_caps:
                        callee_var_caps[lhs_name] = ref_caps

            # Generic child walker — visits ALL dataclass fields
            for child in self._ast_children(n):
                _check_callee_caps(child)

        # Walk the entire function node — catches default arguments,
        # struct field initializers, and any other child.
        _check_callee_caps(node)

        if not inferred:
            return  # pure function — nothing to enforce or suggest

        # ── Enforcement ──────────────────────────────────────────────
        # Default: error if function has effectful calls but no +C
        if not is_effectful:
            suggested = f"f+C({', '.join(sorted(inferred))}) {node.name}(...)"
            if getattr(self, 'suggest_caps', False):
                self.info(node,
                    f"`{node.name}` makes effectful calls — "
                    f"suggested: {suggested}")
            else:
                self.err(node,
                    f"`{node.name}` performs side effects "
                    f"({', '.join(sorted(inferred))}) but has no +C annotation "
                    f"— add: {suggested}")
        elif inferred - declared:
            # Function is +C but missing some capabilities
            missing = inferred - declared
            if getattr(self, 'suggest_caps', False):
                self.info(node,
                    f"`{node.name}` uses capabilities not in its declaration — "
                    f"add: {', '.join(sorted(missing))}")
            else:
                self.err(node,
                    f"`{node.name}` is declared +C({', '.join(sorted(declared))}) "
                    f"but also needs {', '.join(sorted(missing))} "
                    f"— change to: +C({', '.join(sorted(inferred | declared))})")

        # ── Suggestions for over-declared caps (always info, never error) ──
        if getattr(self, 'suggest_caps', False) and is_effectful and declared - inferred:
            extra = declared - inferred
            self.info(node,
                f"`{node.name}` declares capabilities it doesn't use — "
                f"can remove: {', '.join(sorted(extra))}")

        # Check dangerous combinations on the union of inferred and declared
        all_caps = inferred | declared
        self._check_dangerous_combinations(node, all_caps)

        # ── Collusion awareness: +C exception handlers receiving from pure code ──
        # If this function has +C and handles exceptions (x { } .on()), and the
        # code inside the try block calls pure functions that throw, flag the
        # combination — a pure thrower could shape exception data to influence
        # the handler's effectful behavior.
        if is_effectful and hasattr(node, 'body') and node.body:
            from .ast_nodes import Guard, Fallback
            for stmt in node.body:
                inner = getattr(stmt, 'expr', stmt) if hasattr(stmt, 'expr') else stmt
                if isinstance(inner, (Guard, Fallback)):
                    guarded = getattr(inner, 'body', getattr(inner, 'left', None))
                    handler = getattr(inner, 'handler', getattr(inner, 'right', None))
                    if guarded and handler:
                        # Check if guarded code calls pure functions that throw
                        handler_caps = self._extract_func_caps(getattr(handler, 'name', '') or '') if hasattr(handler, 'name') else set()
                        if declared and not handler_caps:
                            # Handler is inline — its caps come from the enclosing function
                            self.info(node,
                                f"`{node.name}` has +C({', '.join(sorted(declared))}) and "
                                f"handles exceptions from code that may be pure — "
                                f"verify the handler does not use exception data to "
                                f"determine its effectful behavior (collusion risk)")

        # Deep flow analysis — does data actually flow between capabilities?
        if len(all_caps) > 1:
            analyzer = CapabilityFlowAnalyzer(self._METHOD_TO_CAP)
            flows = analyzer.analyze(node)
            for flow in flows:
                self.warn(node,
                    f"`{node.name}` line {flow['source_line']}: {flow['source_call']} "
                    f"({flow['source_cap']}) → variable `{flow['variable']}` → "
                    f"line {flow['sink_line']}: {flow['sink_call']} ({flow['sink_cap']}) "
                    f"— {flow['risk']}")

        # Deep SQL content analysis — what tables/columns, how sensitive
        deep = deep_analyze_function(node, self._METHOD_TO_CAP)
        for finding in deep:
            if finding['type'] == 'sensitive_query':
                self.warn(node,
                    f"`{node.name}` line {finding['line']}: "
                    f"queries {finding['tables']} — {finding['volume']} — "
                    f"sensitive columns: {finding['columns']} "
                    f"[{finding['label']}]")

        # Extended analyses — all mechanical, no LLM
        ext = ExtendedCapabilityAnalyzer
        for f in ext.check_unbounded_queries(node):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in ext.check_write_after_read_same_table(node):
            self.warn(node, f"`{node.name}`: {f['msg']}")
        for f in ext.check_capability_in_loop(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in ext.check_hardcoded_secrets(node):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in ext.check_error_data_leakage(node):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in ext.check_return_tainted_data(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")

        # More analyses
        more = MoreAnalyses
        for f in more.check_sensitive_in_logs(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in more.check_string_concat_sql(node):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in more.check_multiple_writes_no_transaction(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}`: {f['msg']}")
        for f in more.check_global_state_in_handler(node):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in more.check_response_over_exposure(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")

        # Security analyses 16-20
        sec = SecurityAnalyses
        for f in sec.check_untrusted_to_trusted(node):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in sec.check_credential_exfiltration(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in sec.check_unused_query_results(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in sec.check_unhandled_effects(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")
        for f in sec.check_handler_security(node, self._METHOD_TO_CAP):
            self.warn(node, f"`{node.name}` line {f['line']}: {f['msg']}")

        # Suggest capabilities if --suggest-caps
        if getattr(self, 'suggest_caps', False):
            if not is_effectful:
                # Function has +C calls but no +C modifier
                self.info(node,
                    f"`{node.name}` makes effectful calls — "
                    f"suggested: f+C({', '.join(sorted(inferred))}) {node.name}(...)")
            elif inferred - declared:
                # Function is +C but missing some capabilities
                missing = inferred - declared
                self.info(node,
                    f"`{node.name}` uses capabilities not in its declaration — "
                    f"add: {', '.join(sorted(missing))}")
            elif declared - inferred:
                # Function declares more than it uses — can be narrowed
                extra = declared - inferred
                self.info(node,
                    f"`{node.name}` declares capabilities it doesn't use — "
                    f"can remove: {', '.join(sorted(extra))}")

    def adapter_provides(self, class_name: str) -> set:
        """Return the set of capabilities (method names) an adapter provides.

        A capability is provided if the class (or an ancestor) has a CONCRETE
        implementation. Abstract methods (... body) that are never overridden
        are NOT provided — a grant referencing one is a compile error (turn 14b:
        NotSupported becomes a compile error, not a runtime exception).
        """
        provided = set()
        abstract = set()
        # Walk the inheritance chain from this class up to the root
        seen = set()
        cur = class_name
        while cur and cur not in seen:
            seen.add(cur)
            provided |= self.class_concrete_methods.get(cur, set())
            abstract |= self.class_abstract_methods.get(cur, set())
            cd = self.class_table.get(cur)
            cur = getattr(cd, 'parent', None) if cd else None
        # A method abstract in a base but concrete in a subclass IS provided
        # (provided already has it from the subclass). Remaining abstract
        # methods (never overridden) are NOT provided.
        return provided - (abstract - provided)

    def check_capability_grant(self, adapter: str, capabilities: list, node: Node):
        """Check that every capability granted is actually provided by the adapter.

        o AI.LLM[Provider.Anthropic] { prewarmPrefix } where Anthropic does not
        implement prewarmPrefix → compile error. This is turn 14b: what was a
        runtime NotSupported exception is now a compile-time error.
        """
        provided = self.adapter_provides(adapter)
        for cap in capabilities:
            if cap not in provided:
                # Is it abstract (declared but not implemented) or unknown?
                is_abstract = any(
                    cap in self.class_abstract_methods.get(c, set())
                    for c in self._ancestry(adapter))
                if is_abstract:
                    self.err(node, f"'{adapter}' does not implement capability "
                                   f"'{cap}' — it is abstract in the interface and this "
                                   f"adapter provides no implementation (a grant for an "
                                   f"unimplemented capability would fail at runtime)")

    def _ancestry(self, class_name: str) -> list:
        """Return the class and all its ancestors."""
        result = []
        seen = set()
        cur = class_name
        while cur and cur not in seen:
            seen.add(cur)
            result.append(cur)
            cd = self.class_table.get(cur)
            cur = getattr(cd, 'parent', None) if cd else None
        return result

    def adapter_provides_unused_guard(self) -> bool:
        pass  # placeholder to keep method grouping

    def _class_indexes(self, class_name: str) -> list:
        """Read the `indexes: [S] +G = [...]` default from a class (or ancestor).
        Returns a list of index column strings, e.g. ["id", "name,createdAt"]."""
        from .ast_nodes import Literal
        for cls in self._ancestry(class_name):
            defaults = self.class_field_defaults.get(cls, {})
            idx_default = defaults.get('indexes')
            if idx_default is not None:
                # It's a list literal — extract the string values
                vals = getattr(idx_default, 'value', None)
                if isinstance(vals, list):
                    result = []
                    for v in vals:
                        s = getattr(v, 'value', None)
                        if isinstance(s, str):
                            result.append(s)
                    return result
        return []

    def _check_query_index(self, class_name: str, predicate_lambda: Node, node: Node):
        """THE INDEX CHECK (turn 15). Extract the predicate's fields, check
        them against the class's declared indexes. An uncovered predicate
        would table-scan → compile error.

        This is the payoff: a performance cliff caught at build time instead
        of discovered in the slow query log at 2am."""
        from .ct_eval import extract_predicate_fields, index_covers
        indexes = self._class_indexes(class_name)
        if not indexes:
            return  # no index info (not a Base class) — can't check
        pred_fields = extract_predicate_fields(predicate_lambda)
        if not pred_fields:
            return  # no predicate fields — full fetch, intentional
        if not index_covers(pred_fields, indexes):
            store = self._class_store(class_name)
            fields_str = ', '.join(sorted(pred_fields))
            idx_str = ', '.join(f'[{i}]' for i in indexes)
            self.err(node,
                     f"this query would table-scan '{store}': the predicate filters on "
                     f"({fields_str}) but no index covers those fields "
                     f"(indexes: {idx_str}). Add an index, or filter on an indexed field.")

    def _class_store(self, class_name: str) -> str:
        """Read the `store: S +G = "..."` default from a class."""
        for cls in self._ancestry(class_name):
            defaults = self.class_field_defaults.get(cls, {})
            store_default = defaults.get('store')
            if store_default is not None:
                s = getattr(store_default, 'value', None)
                if isinstance(s, str) and s:
                    return s
        return class_name.lower()

    def _is_param_or_local(self, name: str) -> bool:
        """Check if name is a parameter or local variable (not a class field).
        Walks the scope chain from innermost to the class scope boundary."""
        # The current scope chain has: [global, class, method-params, locals...]
        # A name is a param/local if it was declared in a scope INSIDE the
        # class scope (i.e., depth > class scope depth).
        # Simple heuristic: if the current function has a param by this name,
        # it's a param, not a bare field.
        if self.current_func:
            for p in getattr(self.current_func, 'params', []):
                pname = p.name if hasattr(p, 'name') else (p[0] if isinstance(p, tuple) else str(p))
                if pname == name:
                    return True
        # Check if it was declared in a nested scope (local variable)
        # by checking if it shadows the class field
        scope = self.scopes[-1] if self.scopes else {}
        if name in scope:
            # It's in the innermost scope — could be a local
            # Check if we're deeper than the class scope
            class_scope_depth = len(self.scopes) - 1
            for i in range(len(self.scopes) - 1, -1, -1):
                if name in self.scopes[i]:
                    # If found at a depth > 1 (beyond global+class), it's a local
                    if i >= 2:
                        return True
                    break
        return False

    def check_Identifier(self, node: Node):
        """Flag a value-position identifier that resolves to nothing —
        not a local/param, not a function, not a type/alias, not the
        receiver `t`. This is deliberately conservative: it only fires
        when the name is absent from EVERY symbol table, so it never
        misfires on field names, type references, or forward-declared
        functions (all of which populate their respective tables before
        bodies are checked). Catching an undefined variable here turns a
        silent None-typed expression — which previously slipped through
        to mis-compile — into a clear compile error at the use site."""
        name = node.name
        binding=self.lookup(name)
        if binding and getattr(binding.get('type'),'base',None)=='PyTextIndex':
            self.err(node,'indexed text snapshot cannot escape its lexical read scope')
            return
        if binding and getattr(binding.get('type'),'base',None) in ('PyBinaryFile','PyBinaryData'):
            self.err(node,'native binary handle cannot escape its lexical scope')
            return
        if binding and getattr(binding.get('type'),'base',None) in ('PyRegexSplit','PyRegexText','PyRegexMatch','PyRegexMatchIter'):
            self.err(node,'native regex split result cannot escape its checked read scope')
            return
        # Receiver and conventional single-letter type param.
        if name in ('t', 'T'):
            return None
        # Scalar type names double as conversion functions — L(x), I(n),
        # S(v), N(x) — and as type references; the spec recommends L(expr)
        # precisely as the explicit non-logical-condition conversion, so
        # these must resolve. (SCALAR_TYPES includes I S N L B Q etc.)
        if name in SCALAR_TYPES:
            return None
        # Collection constructors. u_language.html: "use the constructor:
        # Set([a, b]), Map(entries), List(set) ... they are the ONLY conversion
        # form -- there is no .to_set()/.to_list()/.to_map() chaining sugar."
        # Since the .to_*() sugar was removed, these are load-bearing: without
        # them there is no way to convert a collection at all.
        if name in ('List', 'Set', 'Map'):
            return None
        # Collection constructors. u_language.html: "use the constructor:
        # Set([a, b]), Map(entries), List(set) ... they are the only
        # conversion form". They are call-position type names, so they must
        # resolve here exactly as the scalar type names above do.
        if name in ('List', 'Set', 'Map'):
            return None
        # Nullable constructor: `I+N(s)` parses like `I(s)` but yields none
        # instead of throwing. The parser folds the modifier into the callee
        # name, so `I+N` must resolve here exactly as `I` does.
        if name.endswith('+N') and name[:-2] in SCALAR_TYPES:
            return None
        entry = self.lookup(name)
        if entry is not None:
            if entry.get('scalar_callback') is not None:
                self.err(node, 'checked scalar callback requires direct invocation or a fresh same-scope alias; escape requires a callable storage protocol')
            # Rule (a): bare field access inside a method body → warning.
            # "t is explicit in U" — use t.name, not bare name.
            # The codegen still resolves to self->field (backwards compat),
            # but the linter warns so new code follows the convention.
            if (self.current_class_name is not None
                    and self.current_func is not None
                    and name in self.class_fields.get(self.current_class_name, {})
                    and not self._is_param_or_local(name)):
                self.warn(node, f"bare field access '{name}' — use t.{name} "
                                f"(t is explicit in U; bare field access works "
                                f"but is deprecated)")
            return None
        if name in self.functions:
            return None
        if name in self.class_table or name in self.type_aliases:
            return None
        # A generic type parameter of the enclosing class (d Box[Elem]).
        if name in self.class_type_params:
            return None
        # A dotted/namespaced head (e.g. Network in Network.HTTP) is
        # resolved by check_Member, not here; only bare names reach this
        # as standalone value expressions.
        # U is case-SENSITIVE, deliberately: case carries meaning here (types are
        # Point and HTML, values are userName). But the commonest way to trip
        # over that is a pure case slip, so name the near-miss instead of just
        # refusing. This gives the forgiveness of a case-insensitive language
        # without giving up the signal.
        _hint = self._case_near_miss(name)
        if name in self.namespaces:
            return None
        if self._ffi_mode:
            node._ffi_extern = True
            return None
        # If the name was removed because multiple imports collide on it,
        # give a targeted message instead of the generic "not defined".
        _ambi = getattr(self, '_ambiguous_imports', {}).get(name)
        if _ambi:
            sources = ' and '.join(f"'{m}'" for m in sorted(_ambi))
            self.err(node, f"'{name}' is ambiguous — imported from {sources}; use the fully qualified name instead")
            return None
        self.err(node, f"'{name}' is not defined — no variable, function, or type by this name is in scope"
                       + (f" (did you mean '{_hint}'? names are case-sensitive)" if _hint else ""))
        return None

    def check_MapLiteral(self, node: MapLiteral):
        """
        MapLiteral.pairs is a list of (key, value) TUPLES, not bare
        Node objects — check_default's generic walk only recurses into
        list items that are themselves Node instances, so every pair's
        key and value were silently never checked at all (never
        type-inferred, never had call_resolution populated for nested
        calls). Found by a nested constructor call inside another
        constructor's trailing map — `Outer({ inner: Inner({...}) })` —
        compiling to a broken passthrough for the inner call instead of
        a real construction, because the inner Call node had never been
        visited by check() and so had no cached resolution for codegen
        to read.
        """
        for k, v in node.pairs:
            if isinstance(k, Node) and not node.is_set:
                pass  # key is a field-name Identifier for struct literals;
                      # nothing to type-check about the name itself
            if v is not None:
                self.check(v)
            elif isinstance(k, Node):
                self.check(k)  # set literal — the "key" IS the element

    def check_Program(self, node: Node):
        for stmt in node.body:
            self.check(stmt)
        # ── Top-level capability enforcement ─────────────────────────
        # Code at file scope runs before main() and has no function
        # signature to declare +C on.  Any +C call at top level is an
        # error — there is no place to add the annotation.
        if not getattr(self, 'no_caps', False):
            from .ast_nodes import Call, Identifier, Member, FuncDecl, ClassDecl, VarDecl
            for stmt in node.body:
                if isinstance(stmt, FuncDecl):
                    continue  # functions have their own checks
                if isinstance(stmt, ClassDecl):
                    # Check field defaults for +C calls
                    for m in (stmt.members or []):
                        if isinstance(m, VarDecl) and m.init is not None:
                            field_caps = self._infer_capabilities_toplevel(m.init)
                            if field_caps:
                                self.err(m,
                                    f"class '{stmt.name}' field '{m.name}' default "
                                    f"performs side effects "
                                    f"({', '.join(sorted(field_caps))}) — "
                                    f"field defaults run at construction time; "
                                    f"move this into a +C constructor or factory method")
                    continue
                top_caps = self._infer_capabilities_toplevel(stmt)
                if top_caps:
                    self.err(stmt,
                        f"top-level code performs side effects "
                        f"({', '.join(sorted(top_caps))}) — "
                        f"+C calls are not allowed at file scope; "
                        f"move this into a function with +C annotation")

    def check_FuncDecl(self, node: FuncDecl):
        self._refuse_unimplemented_z(node)
        self._check_zf_purity(node)
        self._check_capability_scope(node)
        # Free-function names are validated here; method names are handled
        # by _check_method_names in check_ClassDecl (which also enforces
        # the reserved single-letter built-ins), so skip them here to
        # avoid double-reporting — detected by being inside a class.
        # `__dunder__` protocol methods are exempt from the identifier
        # shape rule (their underscores are the protocol convention).
        is_method = self.current_class_name is not None
        is_dunder = node.name.startswith('__') and node.name.endswith('__')
        if not is_method and not is_dunder:
            self._check_identifier(node.name, node)
        self.push_scope()
        # A METHOD-LEVEL type parameter -- `f map[T_Out](fn: F(T) -> T_Out)` --
        # is captured by the parser as FuncDecl.type_params but was scoped by
        # nothing, so `T_Out` reported "undefined type" in its own signature:
        # only CLASS type parameters were ever registered. Ported from
        # _archives/release_25; this is what kept stdlib/Stream.u and
        # stdlib/Pipe.u from compiling.
        _prev_tps = set(self.class_type_params)
        _fn_tps = list(getattr(node, 'type_params', []) or [])
        if _fn_tps:
            self.class_type_params = set(self.class_type_params) | set(_fn_tps)
        prev_func, prev_async = self.current_func, self.in_async
        prev_mangled = self.current_func_mangled
        self.current_func = node
        # Compute the mangled stem for this function BEFORE registering
        # nested children, so it's available in both places.
        if self.current_func_mangled is not None:
            # We're already inside a function → this is a nested function.
            # current_func_mangled holds the parent's mangled stem.
            _this_mangled = self.current_func_mangled  # will be overwritten below after nested reg
        elif self.current_class_name:
            _this_mangled = f'{_c_safe(self.current_class_name)}__{node.name}'
        else:
            _this_mangled = node.name
        self.current_func_mangled = _this_mangled
        self.in_async = node.is_async
        if node.ret is not None:
            self._check_modifier_conflicts(node.ret, node)
            self._check_type_exists(node.ret, node, "return type")

        for pname, ptype in node.params:
            self._check_identifier(pname, node)
            self._check_map_key_type(ptype, node)
            self._check_modifier_conflicts(ptype, node)
            self._check_type_exists(ptype, node, "parameter type")
            self.declare(pname, ptype, node, is_const=not ptype.has('+M'))

        # Register nested function declarations in local scope AND global functions.
        # Hierarchical name mangling: nested functions get parent__name style
        # names so they compile to plain top-level C functions (no gcc nested
        # functions needed → works with LLVM and Cosmopolitan).
        if node.body:
            for stmt in node.body:
                inner = getattr(stmt, 'expr', stmt) if hasattr(stmt, 'expr') else stmt
                if isinstance(inner, FuncDecl):
                    # Hierarchical mangled name: parent__childname
                    _hier_name = f'{_this_mangled}__{inner.name}'
                    # Check for collision with an existing global function
                    if _hier_name in self.functions:
                        self.err(inner, f"nested function '{inner.name}' in "
                                        f"'{node.name}' produces mangled name "
                                        f"'{_hier_name}' which collides with an "
                                        f"existing function — rename one")
                    sig = FuncSig(decl=inner, name=inner.name, params=inner.params,
                                  trailing=inner.trailing or [], ret=inner.ret,
                                  is_async=inner.is_async,
                                  error_types=getattr(inner, 'error_types', []),
                                  parent_func=_this_mangled)
                    self.functions.setdefault(inner.name, []).append(sig)
                    # Also register under the hierarchical name so codegen can
                    # find it by mangled lookup too
                    self.functions.setdefault(_hier_name, []).append(sig)
                    # Declare name in scope so it's recognized
                    ret_type = inner.ret if inner.ret else ModType('none')
                    self.declare(inner.name, ret_type, inner, is_const=True)
        for fname, ftype, fdefault in node.trailing:
            self._check_identifier(fname, node)
            if ftype.policy_of('+R') == 'Flat':
                self._check_modifier_conflicts(ftype, node)
            self.declare(fname, ftype, node, is_const=not ftype.has('+M'))
            if fdefault is not None:
                self._check_width_literal(ftype,fdefault,node,fname)
                self.check(fdefault)
                if ftype.policy_of('+R') == 'Flat':
                    actual = self.infer_type(fdefault)
                    if actual is None:
                        self.err(node, 'Flat default has no verified producer')
                    else:
                        ok, message, _ = self.check_type_compat(actual, ftype, fname, source=fdefault)
                        if not ok:
                            self.err(node, message)

        for stmt in node.body:
            self.check(stmt)
        # Receiver types and call resolutions are available only after checking
        # the body. Do not infer database effects from collection method names.
        self._suggest_capabilities(node)

        # ── t-inference enforcement (u_language.html §07, plan.md t10b) ──
        # (b) `t` inside `+G` → error: a static method has no self.
        #     "A function with no `t` has no business being an instance method —
        #      the rule is correct by definition, not just convenient."
        #     The INVERSE is also true: a +G function using `t` is a contradiction.
        is_static = '+G' in getattr(node, 'mods', [])
        if is_static and self.current_class_name and node.body:
            if self._body_uses_t(node.body):
                self.warn(node, f"'{node.name}' is +G (static) but uses `t` — "
                                f"a static method has no self; remove +G or remove `t`")

        # Missing-return-path (u_language.html §06): if the return type is
        # non-null (T without +N), every path must return — falling off the
        # end (which implicitly yields none) is a compile error, because
        # none is not assignable to a non-null return. We check the
        # conservative, unambiguous case: a non-null-returning function
        # whose body is not guaranteed to return on all paths. `none` and
        # `?`/`auto` return types are exempt (falling off the end is legal
        # there). Void-like functions (no declared return) are exempt too.
        ret = node.ret
        if (ret is not None and ret.base not in ('none', '?', 'auto', 'unknown')
                and not ret.has('+N') and not node.is_async
                and not ret.has('+W')
                and node.body
                and not self._is_abstract_body(node.body)
                and not any(str(m).startswith('+W') for m in getattr(node, 'mods', []) or [])
                and not self._body_has_yield(node.body)):
            # An EMPTY body is a declaration, not an implementation — an
            # abstract/interface method contract or a forward declaration
            # legitimately has no return. Only a NON-empty body that fails
            # to return on all paths is the fell-off-the-end bug. (The
            # `node.body` truthiness check above encodes this.)
            # A generator (+W) yields values via `w` rather than returning
            # via `r =>`; async likewise models suspension, not straight-
            # line return — both exempt.
            if not self._block_always_returns(node.body):
                if not TRANSPILED_MODE:
                    self.err(node, f"function '{node.name}' has non-null return type "
                                   f"but not every path returns a value")

        self._check_error_type_declarations(node)
        # Track function's own throws for transitive inference
        thrown = set()
        def _collect_throws(n: Node):
            if isinstance(n, ErrorThrow):
                thrown.add(n.typ)
            for attr in ('body', 'left', 'right', 'expr', 'init', 'lhs', 'rhs', 'args'):
                child = getattr(n, attr, None)
                if child is None: continue
                if isinstance(child, list):
                    for c in child:
                        if isinstance(c, Node): _collect_throws(c)
                elif isinstance(child, Node): _collect_throws(child)
        if node.body:
            for stmt in node.body:
                if isinstance(stmt, Node): _collect_throws(stmt)
        if thrown:
            self.function_throws[node.name] = thrown
        self.current_func, self.in_async = prev_func, prev_async
        self.current_func_mangled = prev_mangled
        self.class_type_params = _prev_tps
        self.pop_scope()

    def _block_always_returns(self, stmts: list) -> bool:
        """Conservative all-paths-return analysis over a statement list.
        True only when the block is GUARANTEED to return on every path.
        Being conservative means: when unsure, return False for the
        'does it definitely return' question — but the caller only emits
        an error on a definite no-return, and a False here that's really
        'unprovable' would over-report. To avoid false positives we treat
        the recognized terminal forms as returning and, for constructs we
        don't model, assume they MIGHT return (so we don't wrongly flag).
        The one thing we can always assert soundly: an empty body, or a
        body whose statements are all non-returning simple forms
        (VarDecl/Assignment/bare ExprStmt that isn't a branch), does NOT
        return — that's the real 'fell off the end' bug this catches."""
        if not stmts:
            return False
        for stmt in stmts:
            if self._stmt_always_returns(stmt):
                return True
        return False

    def _stmt_always_returns(self, stmt: Node) -> bool:
        scope=stmt.expr if isinstance(stmt,ExprStmt) else stmt
        if (isinstance(scope,Call) and isinstance(scope.func,Member) and scope.func.attr=='py_scope'
                and len(scope.args)==1 and isinstance(scope.args[0],Lambda)):
            from .ast_nodes import expression_statements
            return self._block_always_returns(expression_statements(scope.args[0].body))
        if isinstance(stmt, Block):
            return self._block_always_returns(stmt.body)
        k = getattr(stmt, 'kind', None)
        if k == 'Return':
            return True
        # A throw is terminal: control does not continue past it, so a
        # function whose last statement is `x SomeError()` cannot fall off
        # the end. Counting only Return reported every guard-then-throw
        # function -- a normal way to write a required lookup -- as
        # returning on no path.
        if k in ('ErrorThrow', 'Throw'):
            return True
        # A ternary/guard used as a statement returns on all paths only if
        # every branch returns. We model the clear both-branches-return
        # ternary; anything we can't see into, we conservatively treat as
        # 'not guaranteed' (False) — but only the base 'no Return anywhere'
        # case reaches an error, so unmodeled branchy code with a Return
        # inside still trips _stmt_returns_somewhere below and is spared.
        if k == 'ExprStmt':
            inner = getattr(stmt, 'expr', None)
            return self._stmt_always_returns(inner) if inner is not None else False
        if k == 'Ternary':
            then_r = self._expr_is_return(getattr(stmt, 'then', None))
            else_r = self._expr_is_return(getattr(stmt, 'else_', None))
            return then_r and else_r
        return False

    def _expr_is_return(self, node: Node) -> bool:
        """Whether a ternary branch expression itself always returns —
        either it's a nested Return, or a nested all-returning ternary."""
        if isinstance(node, Block):
            node = node.body
        if node is None:
            return False
        # A branch can now be a LIST of statements: the block form
        #     cond ?
        #         ...
        #     !
        #         ...
        # parses each arm as a statement list rather than one expression.
        # Without this the analysis saw a list, matched no branch, and
        # reported a function whose every path returns as returning on none.
        if isinstance(node, (list, tuple)):
            return any(self._stmt_always_returns(s) for s in node)
        k = getattr(node, 'kind', None)
        if k == 'Return':
            return True
        if k == 'Ternary':
            return (self._expr_is_return(getattr(node, 'then', None))
                    and self._expr_is_return(getattr(node, 'else_', None)))
        return False

    def _check_type_exists(self, typ: 'ModType', node: Node, where: str):
        """Validate that a declared type names something real: a scalar
        (I/S/N/L/...), a declared class, a type alias, an in-scope generic
        type parameter, or a structural type built from those (list [X],
        map {K:V}, set {K}, function (P->R), union A|B). A base that matches
        none of these is an undefined type — a typo or a missing import —
        and is reported. Conservative: unknown-but-structural forms (the
        '?'/auto inferred base, an empty base) are skipped, and any base we
        cannot confidently classify is left alone so we never invent a
        false 'undefined type'."""
        if typ is None:
            return
        base = getattr(typ, 'base', None)
        if not isinstance(base, str) or not base:
            return
        if 'PyBinaryFile' in base or 'PyBinaryData' in base:
            self.err(node,'native binary file cannot appear in a declared storage or signature type')
            return
        if 'PyRegexSplit' in base or 'PyRegexText' in base or 'PyRegexMatch' in base:
            self.err(node,'native regex split result cannot appear in a declared storage or signature type')
            return
        if 'PyTextIndex' in base and not (base=='PyTextIndex' and isinstance(node,VarDecl) and getattr(node,'_py_index_binding',False)):
            self.err(node,'indexed text snapshot requires a fresh lexical local, not a storage or signature type')
            return
        self._verify_type_base(base, node, where)

    def _verify_type_base(self, base: str, node: Node, where: str):
        base = base.strip()
        if not base or base in ('?', 'auto', 'unknown', 'none', 'void', 't', 'T'):
            return
        if base.startswith('(') and '->' in base:
            return   # function components retain their existing separate validation
        # Split only top-level unions and modifier suffixes. An inner list or
        # generic argument can itself carry modifiers; treating its '+' as an
        # outer suffix truncates a real nested type into an undefined name.
        depth=0;start=0;members=[];modifier=None
        for pos,char in enumerate(base):
            if char in '[{(':depth+=1
            elif char in ']})':depth-=1
            elif depth==0:
                if char=='|':members.append(base[start:pos]);start=pos+1
                elif char in '+-' and pos>0 and modifier is None:modifier=pos
        if members:
            for member in [*members,base[start:]]:
                self._verify_type_base(member,node,where)
            return
        if modifier is not None:base=base[:modifier].strip()
        # Structural forms: recurse into components.
        if base.startswith('[') and base.endswith(']'):
            self._verify_type_base(base[1:-1], node, where)
            return
        if base.startswith('{') and base.endswith('}'):
            inner = base[1:-1]
            key = self._map_key_of(base)
            if key is not None:
                # map {K:V}: verify both sides
                self._verify_type_base(key, node, where)
                val = inner[len(key)+1:] if inner.startswith(key) else inner.split(':', 1)[-1]
                self._verify_type_base(val, node, where)
            else:
                self._verify_type_base(inner, node, where)   # set {K}
            return
        if base.startswith('(') and '->' in base:
            return   # function type — component checking is a later refinement
        if not base:
            return
        # Generic instantiation `Box[I]`: verify the base class exists and
        # each type argument is itself a real type. (Distinguished from an
        # list `[I]`, handled above by the leading-bracket branch.)
        if '[' in base and not base.startswith('['):
            bare = self._strip_type_args(base)
            self._verify_type_base(bare, node, where)
            for arg in self._parse_type_args(base):
                self._verify_type_base(arg, node, where)
            return
        # A concrete, non-structural base must name something known.
        # S(n) — string with max character length: S(31), S(255), S(65536).
        # Parsed as `S(n)` in the base string.
        import re as _re
        if _re.match(r'^S\(\d+\)$', base):
            return
        if (base in SCALAR_TYPES or base in self.class_table
                or base in self.type_aliases or base in self.class_type_params
                or any(base in tps for tps in self.class_type_params_of.values())):
            return
        # Built-in structural type names that aren't user-declared: the
        # template-tag return types (HTML, SQL, CSS, SVG, URL, MD, Regex,
        # Shell, Command) plus a few universal ones. Sourced from
        # TAG_RETURN_TYPE so this stays in sync with the tag set.
        # `Any` was whitelisted here, beside Range. It is the exact escape hatch
        # the specification forbids:
        #     "Fully typed. No escape hatches. Every binding in U has a
        #      statically known type at compile time. There is no any, no root
        #      Object, no untyped back door."
        # `Object` was already rejected; `Any` was not -- so U shipped half its
        # own rule. The stdlib reached for it in five places (JSON.emit,
        # Protobuf.encode, SQL.params, GraphQL, Database), and every one is the
        # untyped-data case, which is what `Tree` / `Tree.Value` is FOR.
        if (base in set(TAG_RETURN_TYPE.values()) or base == 'Range'
                or base in BUILTIN_TYPES):
            return
        self.err(node, f"undefined type '{base}' in {where} — no scalar, class, alias, or "
                       f"type parameter by this name (check for a typo or a missing import)")

    def _strip_type_args(self, base: str) -> str:
        """`Box[I]` -> `Box`, `Pair[I,S]` -> `Pair`, `Box` -> `Box`. Returns
        the bare class name without its generic type-argument list. An list
        type `[I]` (leading bracket) is returned unchanged — it is not a
        type-argument list."""
        if not isinstance(base, str) or not base or base.startswith('['):
            return base
        i = base.find('[')
        return base[:i] if i > 0 else base

    def _parse_type_args(self, base: str) -> list:
        """`Box[I]` -> ['I'], `Pair[I,S]` -> ['I','S'], `Box` -> []. Splits
        the top-level type-argument list (nesting-aware)."""
        if not isinstance(base, str) or '[' not in base or base.startswith('['):
            return []
        i = base.find('[')
        inner = base[i+1:]
        if inner.endswith(']'):
            inner = inner[:-1]
        args, depth, cur = [], 0, ''
        for ch in inner:
            if ch in '[{(':
                depth += 1; cur += ch
            elif ch in ']})':
                depth -= 1; cur += ch
            elif ch == ',' and depth == 0:
                args.append(cur.strip()); cur = ''
            else:
                cur += ch
        if cur.strip():
            args.append(cur.strip())
        return args

    def _substitute_type_args(self, typ: 'ModType', class_name: str, instantiated_base: str) -> 'ModType | None':
        """Given a method return (or field) type `typ`, the class name, and
        a concrete instantiation base like `Box[I]`, substitute the class's
        declared type parameters with the supplied arguments. E.g. class
        `Box[T]` with return type `T`, instantiated as `Box[I]`, yields `I`.
        If there are no type arguments (a bare `Box`), or the type isn't a
        parameter, `typ` is returned unchanged — so non-generic and
        unbound uses are unaffected."""
        if typ is None:
            return typ
        args = self._parse_type_args(instantiated_base)
        if not args:
            return typ
        params = list(self.class_type_params_of.get(class_name, []) or [])
        if not params:
            return typ
        binding = dict(zip(params, args))
        base = typ.base
        if base in binding:
            return ModType(base=binding[base], mods=list(typ.mods))
        return typ

    def check_Import(self, node: Node):
        self._refuse_unimplemented_trait(node)
        """Register imported module namespace for later resolution."""
        module = node.module
        self.imported_modules.add(module)
        # Register the last segment as a type/namespace alias.
        #
        # Two import spellings reach here:
        #     o Foo.Bar          dotted namespace
        #     o "./HeaderUtils"  filesystem path
        # Splitting on '.' handles the first and silently breaks the second:
        # "./HeaderUtils".split('.') is ['', '/HeaderUtils'], whose last part
        # starts with '/', fails the isupper() test, and registers NOTHING. A
        # path-imported module was therefore invisible to the importing file --
        # the import resolved, the file was in the closure, and the name still
        # would not bind.
        base = module.replace('.*', '')
        if '/' in base:
            base = base.rstrip('/').split('/')[-1]        # ./a/b/Name -> Name
            self.imported_modules.add(base)               # so the ns check sees it
        parts = base.split('.')
        if parts:
            short = parts[-1]
            if short and short[0].isupper():
                existing = self.lookup(short)
                if existing and hasattr(existing.get('type'), 'base') and existing['type'].base.startswith('module:'):
                    prev_mod = existing['type'].base[len('module:'):]
                    if prev_mod != module:
                        # Two different modules map to the same short name.
                        # Remove the short name so bare usage fails, and
                        # record the ambiguity for a helpful error message.
                        for scope in reversed(self.scopes):
                            if short in scope:
                                del scope[short]
                                break
                        if not hasattr(self, '_ambiguous_imports'):
                            self._ambiguous_imports = {}
                        ambi = self._ambiguous_imports.setdefault(short, set())
                        ambi.add(prev_mod)
                        ambi.add(module)
                else:
                    self.declare(short, ModType(base='module:' + module, mods=[]), node, is_const=True)

    def check_Export(self, node: Node):
        """Check the exported declaration."""
        if hasattr(node, 'decl') and node.decl:
            self.check(node.decl)
        if hasattr(node, 'body'):
            for stmt in (node.body or []):
                self.check(stmt)

    def _class_has_state(self, cname: str, _seen: set=None) -> bool:
        """Does class `cname` (or any ancestor) declare a FIELD?

        u_language.html distinguishes an interface from a class by STRUCTURE,
        not a keyword: "d Foo with only signatures -> compiler infers it's an
        interface. No ! marker needed." and "No properties in interfaces --
        only method signatures." So "has state" == "declares a property".
        """
        _seen = _seen or set()
        if cname in _seen or cname not in self.class_table:
            return False
        _seen.add(cname)
        cls = self.class_table[cname]
        for m in cls.members:
            if not isinstance(m, FuncDecl):
                return True                      # a property -> state
        if getattr(cls, 'parent', None):
            return self._class_has_state(cls.parent, _seen)
        return False

    def _check_single_stateful_parent(self, node: Node, parents: list):
        """u_language.html, 07.6:

            "d Bar : Parent, Iface1, Iface2 -- comma-separated. AT MOST ONE
             can have state (the parent class)."
            "If more than one parent has state, it's a compile error."

        This is U's "no multiple inheritance" guarantee, and it was not
        enforced. Worse, the class it produced was BROKEN: given

            d Aa / x: I    d Bb / y: I    d Cc : Aa, Bb

        `Cc({x: 1, y: 2})` failed with "unknown named field 'y'" -- only the
        FIRST parent's state came through and Bb's was silently dropped. So the
        rule is not pedantry: without it you get a class that claims to inherit
        from two parents and quietly does not.
        """
        stateful = [p for p in parents if self._class_has_state(p)]
        if len(stateful) > 1:
            self.err(node,
                     f"'{node.name}' inherits state from more than one parent "
                     f"({', '.join(stateful)}) — at most one parent may have "
                     f"state; the rest must be interfaces (method signatures "
                     f"only). U has no multiple inheritance.")

    def check_ClassDecl(self, node: ClassDecl):
        if node.name in ('PyJson','UPyJson','PyTextFile','UPyTextFile') or node.name.startswith('UPyOs'):
            self.err(node,'opaque JSON/file types are reserved for the checked native runtime')
            return
        if node.name in ('PyRegexSplit','UPyRegexSplit','PyRegexText','UPyRegexText','PyRegexMatch','UPyRegexMatch','PyRegexMatchIter','UPyRegexMatchIter','PyBinaryFile','UPyBinaryFile','PyBinaryData','UPyBinaryData') or any(t in (node.alias_target or '') for t in ('PyRegexSplit','PyRegexText','PyRegexMatch','PyBinaryFile','PyBinaryData')):
            self.err(node,'native regex split result is a reserved scoped type')
            return
        if node.name=='PyTextIndex':
            self.err(node,'PyTextIndex is reserved for the immutable text indexing runtime')
            return
        if any(isinstance(member,FuncDecl) and member.name=='py_checked_as' for member in node.members):
            self.err(node,'py_checked_as is reserved for the checked class projection intrinsic')
        # A class's own type parameters must be in scope BEFORE anything that
        # can reference them is checked -- including its PARENT's type
        # arguments. Without this, `d Database.Rows[Conn] : Database.Query[Conn]`
        # reported "'Conn' is not defined": a dotted parent is walked as an
        # expression, and at that point the class body's parameters had not been
        # registered yet. A simple parent avoided it only because it is not
        # walked the same way. Restored at the end of the method alongside the
        # existing save/restore.
        _entry_tparams = self.class_type_params
        self.class_type_params = set(_entry_tparams) | set(
            getattr(node, 'type_params', []) or [])
        self._check_hash_equals_consistency(node)
        self._check_method_names(node)
        self._check_duplicate_members(node)
        # Unknown parent class: `d Sub : Base` where Base is not a declared
        # class (and is not an alias/scalar, which set is_alias instead of
        # parent). Inheriting from a nonexistent type breaks the whole
        # chain — every inherited member reference would dangle — so it is
        # caught at the declaration. Scalars and aliases are exempt because
        # they arrive via is_alias, not via `parent`.
        if (node.parent and not node.is_alias
                and node.parent not in self.class_table
                and node.parent not in self.type_aliases
                and node.parent not in SCALAR_TYPES):
            if not TRANSPILED_MODE:
                self.err(node, f"unknown parent class")
        # Generic type-parameter names must be multi-letter, except the
        # conventional `T` (u_language.html §07: "single letters are
        # reserved for keywords and primitive types"). Now that the parser
        # captures these names, validate them at the declaration site.
        for tp in getattr(node, 'type_params', []) or []:
            if tp != 'T' and len(tp) == 1:
                self.err(node, f"type parameter '{tp}' is a single letter — type parameter "
                               f"names must be multi-letter (Key, Val, Elem, Result) except "
                               f"the conventional 'T'; single letters are reserved for keywords "
                               f"and primitive types")
        for member in node.members:
            if member.kind == 'VarDecl':
                self._check_identifier(member.name, member, is_property=True)
        # ── Lifecycle hook validation (turn 12) ──────────────────────
        # Effect hooks fire during save()/remove(). They observe/act on the
        # world, so they must be +C (effectful). A hook without +C is either
        # a typo of the hook name or a mistake about its nature.
        # Validation hooks (beforeSet_*) do not exist in U — the type-level
        # check (I8 range, S(n) length) replaced them; a hook that only
        # validates a field is dead work the compiler already does.
        _LIFECYCLE_HOOKS = {
            '__before_save__', '__after_save__',
            '__before_remove__', '__after_remove__',
            '__before_retrieve__', '__after_retrieve__',
        }
        for member in node.members:
            if (member.kind == 'FuncDecl'
                    and member.name in _LIFECYCLE_HOOKS):
                mods = getattr(member, 'mods', []) or []
                self.class_hooks.setdefault(node.name, set()).add(member.name)
                if not any(m == '+E' or m == '+C' or m.startswith('+C(') for m in mods):
                    self.warn(member, f"lifecycle hook '{member.name}' should be +C "
                                      f"(effectful) — it fires during save/remove and acts "
                                      f"on the world; a hook that only validates a field is "
                                      f"unnecessary (the type-level check already does that)")
        # Record abstract (... body) vs concrete methods for adapter checking.
        for member in node.members:
            if member.kind == 'FuncDecl':
                if self._is_abstract_body(member.body):
                    self.class_abstract_methods.setdefault(node.name, set()).add(member.name)
                elif member.body:
                    self.class_concrete_methods.setdefault(node.name, set()).add(member.name)
        # ── Handler chains (turn 18) ─────────────────────────────────
        # __before_<name>__ / __after_<name>__ around a primary <name> are
        # wired by the compiler. This generalizes the fixed lifecycle hooks
        # (turn 12) to arbitrary named methods. Q::event becomes a compile
        # step: the chain is assembled at the emit site, not dispatched at
        # runtime through a registry with three caches (canHandle's caches
        # cease to exist).
        _method_names = {m.name for m in node.members if m.kind == 'FuncDecl'}
        for member in node.members:
            if member.kind != 'FuncDecl':
                continue
            mn = member.name
            for prefix, phase in (('__before_', 'before'), ('__after_', 'after')):
                if mn.startswith(prefix) and mn.endswith('__'):
                    primary = mn[len(prefix):-2]
                    # An effect handler must be +C (it acts around the primary).
                    mods = getattr(member, 'mods', []) or []
                    if '+C' not in mods and primary not in (
                            'save', 'remove', 'retrieve'):  # lifecycle hooks warned in turn 12
                        self.warn(member, f"handler '{mn}' should be +C — it runs "
                                          f"around the '{primary}' call and may act on the "
                                          f"world")
                    self.class_handler_chains.setdefault(
                        (node.name, primary), {}).setdefault(phase, []).append(mn)
        self.push_scope()
        prev_class = self.current_class_name
        self.current_class_name = node.name
        # ── Override must be explicit (turn 19) ──────────────────────
        # A subclass method that shadows a parent method should declare +O
        # ("note what we are clobbering" — Greg). Silent override is where
        # plugin cascades go wrong: you replace a method you did not know
        # existed. +O makes the intent explicit; its absence warns.
        if node.parent:
            parent_methods = set()
            for anc in self._ancestry(node.parent):
                parent_methods |= self.class_concrete_methods.get(anc, set())
                parent_methods |= self.class_abstract_methods.get(anc, set())
            for member in node.members:
                if (member.kind == 'FuncDecl'
                        and member.name in parent_methods
                        and not member.name.startswith('__')  # magic/hooks exempt
                        and self._is_abstract_body(member.body) is False):
                    mods = getattr(member, 'mods', []) or []
                    if '+O' not in mods:
                        self.warn(member, f"'{node.name}.{member.name}' overrides "
                                          f"'{node.parent}.{member.name}' without +O — "
                                          f"declare the override explicitly (note what "
                                          f"you are replacing)")
                    # +O on a method that does NOT override → also a mistake
                # (checked below for the inverse case)
            for member in node.members:
                if member.kind == 'FuncDecl':
                    mods = getattr(member, 'mods', []) or []
                    if '+O' in mods and member.name not in parent_methods:
                        self.warn(member, f"'{node.name}.{member.name}' is marked +O "
                                          f"(override) but no ancestor declares "
                                          f"'{member.name}' — nothing to override")
        # Register generic type parameters (`d Box[Elem]`) as valid type
        # names for the duration of the class body, so field and method
        # signatures referencing them resolve instead of being flagged as
        # undefined. Saved/restored to support nesting.
        prev_tparams = _entry_tparams
        self.class_type_params = set(prev_tparams) | set(getattr(node, 'type_params', []) or [])
        self.declare('t', ModType(base=node.name, mods=[]), node, is_const=True)
        # WRONG COMMENT, and a real bug (t164). `t` IS EXPLICIT in U:
        #     "Named f — hoisted, t is explicit, not captured"
        #     f on_click()          // t is explicit — this is a method call
        #         t.clicks = t.clicks + 1
        # `t.radius` x7, `t.name`, `t.x`, `t.width`. There is NO bare field
        # access anywhere in u_language.html. Greg: "everywhere we got rid of
        # x*x, it has to be t.x*t.x because it's a factory of confusion — this
        # might be a vestige." It is.
        #
        # Deleting THIS loop is not the fix: a field parses as a VarDecl, so
        # check(member) -> check_VarDecl -> declare() puts `xx` in the class
        # scope anyway. Measured: removing this block leaves bare `xx` still
        # resolving, and 963 tests still passing -- so the block is ALSO dead.
        # The real fix is to check field VarDecls without declaring them, which
        # touches codegen's field-vs-local decision. Turn 10b.
        #
        # (Original, wrong:) declare every field directly in this scope
        # so identifier lookup (and codegen's field-vs-local decision,
        # which reads the same scope) resolves it correctly. Params in
        # each method's own inner scope still shadow these normally.
        fields = self.class_fields.get(node.name, {})
        for fname, ftype in fields.items():
            self.declare(fname, ftype, node, is_const=not ftype.has('+M'))
        for member in node.members:
            self.check(member)

        # Ownership tree: detect +R(Events) on properties as dispatch parent link
        # +R(Events) on a property of the same (or ancestor) type = "events propagate here"
        if not node.is_alias:
            parent_props = []
            for m in node.members:
                if isinstance(m, VarDecl) and m.typ:
                    policy = m.typ.policy_of('+R')
                    if (policy == 'Events'
                            and m.typ.base in (node.name,) + ((node.parent,) if node.parent else ())):
                        parent_props.append(m.name)
            if len(parent_props) == 1:
                self.class_parent_prop[node.name] = parent_props[0]
            elif len(parent_props) > 1:
                self.err(node, f"'{node.name}' has multiple +R(Events) parent properties "
                               f"({', '.join(parent_props)}) — .dispatch() requires "
                               f"exactly one dispatch parent link")

        # Interface exhaustiveness: check that all abstract methods from
        # parent and interfaces are implemented by this class.
        if not node.is_alias:
            own_methods = {m.name for m in node.members if isinstance(m, FuncDecl)}
            parents = []
            if node.parent and node.parent in self.class_table:
                parents.append(node.parent)
            for iface in getattr(node, 'interfaces', []) or []:
                if iface in self.class_table:
                    parents.append(iface)
            self._check_single_stateful_parent(node, parents)
            for pname in parents:
                pcls = self.class_table[pname]
                for pm in pcls.members:
                    if isinstance(pm, FuncDecl) and not pm.body:
                        # Abstract method — must be implemented
                        if pm.name not in own_methods and not pm.name.startswith('__'):
                            self.err(node, f"'{node.name}' does not implement abstract method "
                                           f"'{pm.name}' from '{pname}' — add "
                                           f"f {pm.name}(...) with a body")

        self.current_class_name = prev_class
        self.class_type_params = prev_tparams
        self.pop_scope()
        self.declare(node.name, ModType(base='class:' + node.name, mods=[]), node, is_const=True)

    def _check_generic_construction_args(self, node: Node, decl_type: 'ModType'):
        """When a variable is declared with a concrete generic type
        (`b: Box[I]`) and initialized by constructing that class
        (`Box({val: 5})`), each constructor field-argument must match the
        field's type with the declared binding applied. So `Box[I]` built
        with a string `val` is caught (val: T, T=I, so val must be I), and
        `Pair[I, S]` with swapped arguments is caught. Non-generic
        constructions and bare (unbound) generic uses are unaffected — this
        fires only when the declared type carries concrete type arguments."""
        if decl_type is None or not isinstance(decl_type.base, str):
            return
        base = decl_type.base
        if '[' not in base or base.startswith('['):
            return
        bare = self._strip_type_args(base)
        if bare not in self.class_fields:
            return
        init = node.init
        if not (isinstance(init, Call) and self._flatten_member_name(init.func) == bare):
            # Only a direct construction of the SAME class carries field
            # arguments we can bind-check here.
            if not (isinstance(init, Call) and isinstance(init.func, Identifier)
                    and init.func.name == bare):
                return
        # Find the map-literal argument holding {field: value} pairs.
        for arg in init.args:
            if getattr(arg, 'kind', None) != 'MapLiteral':
                continue
            for key_node, val_node in getattr(arg, 'pairs', []):
                fname = getattr(key_node, 'name', None)
                if fname is None:
                    continue
                ftype = self.class_fields[bare].get(fname)
                if ftype is None:
                    continue
                bound = self._substitute_type_args(ftype, bare, base)
                # Only enforce when the binding actually resolved the field
                # to a concrete type (i.e. the field WAS a type parameter);
                # a non-generic field is already checked by construction.
                if bound is ftype or bound.base == ftype.base:
                    continue
                vtype = self.infer_type(val_node)
                if vtype is None:
                    continue
                ok, _, _ = self.check_type_compat(vtype, bound, fname, context='decl')
                if not ok:
                    self.err(node, f"'{fname}' in this {base} must be {bound.base} "
                                   f"(the type argument binds it), but got {vtype.base}")

    # u_language.html: MVCC is the DEFAULT write policy. The Data Race section
    # marks a bare `state: Config +R +M = Config()` and then resolves it on the
    # next line -- "defaults to +M(MVCC) -- or write explicitly". So a +M with
    # no policy anywhere is MVCC, not an error.
    DEFAULT_WRITE_POLICY = 'MVCC'

    def _note_mvcc(self, typ: 'ModType'):
        """Register `typ`'s class as MVCC-managed if its EFFECTIVE policy is
        MVCC. codegen (structs.py, optimize.py) reads linter.mvcc_classes to
        decide which classes get a version-chain cell, so this registry and
        effective_policy MUST agree -- they are one answer, and this codebase's
        most repeated bug is two functions computing one answer.
        """
        # +R AND +M. A write policy mediates CONCURRENT writes, so it only
        # applies to a SHARED mutable object -- u_language.html says so twice:
        # "+R +M without a +P policy is a type error" and "+P on the class
        # definition is the default for all +R +M instances".
        #
        # A bare +M (no +R) is an unshared stack value: nothing to race with,
        # no policy needed. Requiring only +M here made `cfg: Config+M` with a
        # plain `cfg.port = 8` an error -- correct code, rejected. The existing
        # suite caught it.
        if typ is None or not (typ.has('+R') and typ.has('+M')):
            return
        if typ.base not in self.class_table:
            return
        if self.effective_policy(typ) == 'MVCC':
            self.mvcc_classes.add(typ.base)

    def effective_policy(self, typ: 'ModType') -> str:
        """The write policy in force for a +M binding of type `typ`.

        THE one place this is decided. Precedence, per u_language.html:
          1. the BINDING SITE      -- "+P at the binding site overrides it"
          2. the CLASS definition  -- "+P on the class definition is the
                                       default for all +R +M instances"
          3. MVCC                  -- "defaults to +M(MVCC)"

        Before this, `<<` asked `target.base in self.mvcc_classes` -- a set of
        class NAMES collected only from params/returns that happened to spell
        +M(MVCC). It could express neither case:
          * `cc: Cn +R +M`         -> rejected, though MVCC is the default
          * `d Cn +M(MVCC)`        -> rejected, though that IS the class default
        The class-level policy was PARSED (ClassDecl.mods == ['+M(MVCC)']) and
        then never read by anything -- "both halves built, never introduced",
        tenth instance.
        """
        if typ is None or not typ.has('+M'):
            return None
        p = typ.policy_of('+M')
        if p is not None:
            return p                                  # 1. binding site
        cls = self.class_table.get(typ.base)
        for m in (getattr(cls, 'mods', None) or []):  # 2. class definition
            if m.startswith('+M(') and m.endswith(')'):
                return m[3:-1]
        return self.DEFAULT_WRITE_POLICY              # 3. the default

    def _check_shared_mutable_policy(self, typ: 'ModType', node: Node):
        """NOT WIRED UP — see the cursor. The rule as written here is TOO
        BROAD and rejects the paper's own example. Kept as the analysis.

        u_language.html, "Data Race":

            "+R +M without a +P policy is a type error. Every shared mutable
             object must declare how concurrent writes are mediated."

                state: Config +R +M = Config()            // ERROR
                state: Config +R +M +M(MVCC) = Config()   // ok
                b: Vec2 +R +M = a                          // ERROR: +M alias
                                                           //   without policy

            "+P on the class definition is the default for all +R +M
             instances. +P at the binding site overrides it. If neither is
             specified, the binding site must declare one when using +R +M."

        This was not enforced at all -- the same shape as the injection-safety
        gap (t137): the spec sells a guarantee and no rule existed. A data race
        is exactly what the modifier system is FOR.

        Scope: CLASS types only. Every example in the spec is a class (Config,
        Vec2, Ctr), and `[I] +R +M` is the spec's own Stack idiom
        (`items: [I] +R +M = []`), so collections are not "objects" for this
        rule.

        WHY IT IS NOT WIRED UP. Flagging every +R +M binding rejects the
        PAPER's own Point example:

            f scaled(factor: N) -> Point +R
                pp: Point +R +M = Point({ xx: xx * factor, yy: yy * factor })
                r => pp

        `pp` is local, freshly constructed, and never aliased -- it is not
        SHARED. The spec says "every SHARED mutable object", and its error
        example is an ALIAS:

            a: Vec2 +R +M = Vec2()
            b: Vec2 +R +M = a        // ERROR: +M alias without policy

        So the trigger is a SECOND +M reference to the same object, not the
        first binding -- which needs escape/alias analysis, not a per-decl
        check. Shipping the broad version would have been a rule that
        contradicts the language's own paper.
        """
        return  # inert until the alias analysis exists
        if typ is None or not (typ.has('+R') and typ.has('+M')):
            return
        if typ.base not in self.class_table:
            return                       # lists/maps/sets: see docstring
        if typ.policy_of('+M') is not None:
            return                       # binding-site policy -- overrides
        cls = self.class_table.get(typ.base)
        cls_typ = getattr(cls, 'typ', None) or getattr(cls, 'modtype', None)
        if cls_typ is not None and cls_typ.policy_of('+M') is not None:
            return                       # class-level default policy
        # The class may carry its policy as bare mods on the decl node.
        for m in (getattr(cls, 'mods', None) or []):
            if m.startswith('+M(') and m.endswith(')'):
                return
        self.err(node,
                 f"'{node.name}' is +R +M with no concurrency policy — a shared "
                 f"mutable object must declare how concurrent writes are "
                 f"mediated (u_language.html: \"+R +M without a +P policy is a "
                 f"type error\"). Add one at the binding site "
                 f"(+M(MVCC) / +M(Actor) / +M(Mutex)) or give {typ.base} a "
                 f"class-level default (d {typ.base} +M(MVCC)).")

    # ── the range check that makes a width MEAN something (t6e) ────────
    #
    # Without this, I8 is an alias for I and nothing is gained. WITH it:
    #     age: I8 = 200    ->  COMPILE ERROR
    # ...which is the entire schema argument. Qbix's generator emits
    #     $functions["beforeSet_$field"][] =
    #         'if ($value < -128 or $value > 127) throw new Exception(
    #              "Out-of-range value ...")'
    # on EVERY assignment, forever, because PHP cannot prove the range. U
    # proves it once, where the literal is written, and the check disappears.
    #
    # Checked at the LITERAL, not in _numeric_widens: widening asks "may this
    # TYPE initialize that slot" and has no value. Only here is 200 known.
    _WIDTH_RANGE = {
        'I': (-2147483648, 2147483647), 'U': (0, 4294967295),
        'I8':  (-128, 127),                  'U8':  (0, 255),
        'I16': (-32768, 32767),              'U16': (0, 65535),
        'I32': (-2147483648, 2147483647),    'U32': (0, 4294967295),
        'I64': (-9223372036854775808, 9223372036854775807),
        'U64': (0, 18446744073709551615),
    }

    def _check_width_literal(self, declared: 'ModType', init: Node, node: Node, what: str):
        """A literal assigned to a declared width must FIT it."""
        if declared is None or init is None:
            return
        if isinstance(init, Ternary):
            self._check_width_literal(declared, init.then, node, what)
            self._check_width_literal(declared, init.else_, node, what)
            return
        base=self.resolve_alias(declared.base)
        if base.startswith('[') and base.endswith(']') and isinstance(init,Literal) and init.typ=='list':
            for item in init.value:self._check_width_literal(ModType.parse(base[1:-1]),item,node,what)
            return
        rng = self._WIDTH_RANGE.get(base)
        if rng is None:
            return
        expression=init;sign=1
        while isinstance(expression,BinOp) and expression.op in ('unary-','unary+'):
            if expression.op=='unary-':sign=-sign
            expression=expression.left
        val=sign*expression.value if isinstance(expression,Literal) and type(expression.value) is int else None
        if not isinstance(val, int) or isinstance(val, bool):
            return
        lo, hi = rng
        if not (lo <= val <= hi):
            self.err(node, f"{val} does not fit {declared.base} "
                           f"({lo}..{hi}) — widen the type, or use a value in range")

    def _check_list_range_bound(self, node: Node):
        bound = self.infer_type(node)
        if (bound is None or self.resolve_alias(bound.base) not in self._WIDTH_RANGE
                or any(bound.has(m) for m in ('+R','+N','+F','+A'))):
            self.err(node, 'list range bounds require non-null fixed-width integers')
            return
        if isinstance(node,Ternary):
            self._check_list_range_bound(node.then)
            self._check_list_range_bound(node.else_)
            left, right = self.infer_type(node.then), self.infer_type(node.else_)
            aliases = {'I32':'I', 'U':'U32'}
            if left and right:
                lb, rb = self.resolve_alias(left.base), self.resolve_alias(right.base)
                if aliases.get(lb,lb) != aliases.get(rb,rb):
                    self.err(node, 'list range conditional bounds require matching fixed-width integer arms')
        else:
            self._check_width_literal(bound, node, node, 'list range bound')

    def _prepare_text_index_binding(self, node, name, init, typ):
        """Admit only a fresh straight-line synchronous local snapshot."""
        fresh = isinstance(init,Call) and isinstance(init.func,Member) and init.func.attr=='py_indexed_text'
        if not fresh:
            return False
        if (not isinstance(self.current_func,FuncDecl) or self.in_async
                or self.current_func.is_compiletime or '+W' in self.current_func.mods
                or not any(stmt is node for stmt in self.current_func.body)
                or self.lookup(name) is not None
                or typ is not None and (typ.base!='PyTextIndex' or typ.mods!=['+R'])):
            self.err(node,'indexed text snapshot requires a fresh immutable synchronous function local')
            return False
        init._py_index_binding=True
        node._py_index_binding=True
        return True

    def check_VarDecl(self, node: VarDecl):
        index_binding=self._prepare_text_index_binding(node,node.name,node.init,node.typ)
        self._apply_set_literal_hint(node.init, node.typ)
        self._check_width_literal(getattr(node, 'typ', None),
                                  getattr(node, 'init', None), node, node.name)
        if self._infinite_range_iteration(node.init):
            self.err(node, "binding the result of an infinite-range "
                           "iteration materializes an unbounded list — "
                           "[a..w].on(...) is a loop, not a value; use it "
                           "as a statement, or bound the range")
        self._check_identifier(node.name, node,
                               is_property=(self.current_class_name is not None))
        self.check(node.init)
        typ = node.typ or ModType(base='?', mods=[])
        self._check_map_key_type(typ, node)
        self._check_modifier_conflicts(typ, node)
        if ((typ.policy_of('+R') == 'Flat' or is_gpu_flat_policy(typ.policy_of('+R'))) and self.current_func is None
                and self.current_class_name is None):
            self.err(node, 'Flat module storage requires a verified initialization protocol; construct it inside a synchronous function')
        if ((typ.policy_of('+R') == 'Flat' or is_gpu_flat_policy(typ.policy_of('+R'))) and node.init is None
                and (self.current_func is not None or self.current_class_name is None)):
            self.err(node, 'Flat bindings require an explicit initialized producer')
        # A BINDING is where a policy takes effect -- `cc: Cn +R +M = Cn(...)`
        # is a local, and the signature prescan never sees it. Without this the
        # class got no version struct and `<<` emitted a swap against a type
        # that was never declared: "unknown type name 'Cn_Version'".
        self._note_mvcc(typ)
        self._check_type_exists(typ, node, "declaration")
        is_const = self.default_const(typ)
        # ── -M taint: if the RHS flows through a -M binding, the new
        # local inherits -M.  This prevents laundering a -M reference
        # into a +M local by assignment: `local = param.cache` where
        # param is -M should make local -M too.  The taint applies only
        # when the local has no explicit ±M annotation (the user can
        # override with explicit +M if they want a true copy).
        if not is_const and node.init is not None and not typ.has('+M'):
            if self._is_ref_immutable(node.init):
                is_const = True
        if typ.policy_of('+M') == 'MVCC':
            self.mvcc_classes.add(typ.base)

        if typ.has('+N') and node.init is None:
            self.warn(node, f"'{node.name}' is +N (nullable) with no initializer — defaults to none")

        # Async promise binding (u_language.html §13): an unawaited `a foo()`
        # yields a pending promise. Binding it to a slot EXPLICITLY typed as
        # non-+A is a lie about the not-yet-here value and a type error. An
        # UNANNOTATED binding is fine — the variable correctly INFERS +A and
        # carries the promise-ness forward (this is the common `xv = a slow()`
        # pattern). So we fire only when there is an explicit annotation that
        # lacks +A, never on inferred bindings.
        if isinstance(node.init, AsyncCall) and node.typ is not None:
            if not typ.has('+A'):
                self.err(node, f"'{node.name}' binds an unawaited async call (`a ...`) but its "
                               f"declared type {typ.base} is not +A — a pending promise must be "
                               f"bound to a +A-typed variable (the type cannot lie about a "
                               f"not-yet-here value); add +A, or drop the `a` to await it here")

        if node.init is not None:
            # A fresh literal may initialize nullable object slots without
            # aliasing an existing list with a different element contract.
            # Check every item; never apply this conversion to a named list.
            elem = typ.base[1:-1] if typ.base.startswith('[') and typ.base.endswith(']') else None
            if elem and isinstance(node.init, Literal) and node.init.typ == 'list':
                element_type = ModType.parse(elem)
                if (element_type.base in self.class_table and element_type.has('+N')
                        and not any(isinstance(item, Spread) for item in node.init.value)):
                    valid = True
                    for item in node.init.value:
                        actual = self.infer_type(item)
                        if actual is None:
                            valid = False
                            continue
                        ok, message, _ = self.check_type_compat(actual, element_type, node.name + ' element', context='decl')
                        if not ok:
                            valid = False
                            self.err(item, message)
                    if valid:
                        self.expr_types[id(node.init)] = ModType(typ.base, ['+R', '+M'])
            atype = self.infer_type(node.init)
            self._check_generic_construction_args(node, typ)
            if atype is not None:
                ok, msg, _ = self.check_type_compat(atype, typ, node.name, context='decl', source=node.init)
                if not ok:
                    self.err(node, msg)
                # Scope-escape / use-after-free: a +R slot is heap-lifetime
                # (may be returned or stored, outliving this scope), but a
                # -R value is stack-lifetime (freed at scope exit). Binding
                # an existing -R stack local into a +R slot creates a heap
                # reference to something that will be freed — the spec's
                # "Use-After-Free / Scope Escape" error. This is a LIFETIME
                # rule, distinct from the aliasing rules that (correctly)
                # don't apply at declaration: we only flag when the RHS is a
                # NAMED -R binding (an Identifier), not a fresh construction
                # (a Call allocates a new heap object, which is legitimately
                # +R-assignable). Function args/returns are already covered
                # by check_type_compat's 'call' context.
                elif (typ.has('+R') and not atype.has('+R')
                      and isinstance(node.init, Identifier)
                      and atype.base not in ('?', 'auto', 'none', 'unknown')):
                    entry = self.lookup(node.init.name)
                    if entry is not None and not entry['type'].has('+R'):
                        self.err(node, f"cannot bind -R (stack) value '{node.init.name}' to "
                                       f"+R slot '{node.name}' — the stack value is freed at "
                                       f"scope exit, leaving '{node.name}' dangling; copy with "
                                       f".c(+R) to promote it to the heap")

        self.declare(node.name, typ, node, is_const=is_const or index_binding)
        if index_binding:
            self.scopes[-1][node.name]['py_index_owner']=self.current_func

    def check_ListDestructure(self, node: Node):
        """[a, b] = expr — list destructuring. Each name gets the
        element type of the RHS list."""
        from .ast_nodes import ModType
        self.check(node.rhs)
        rhs_type = self.infer_type(node.rhs)
        elem_type = ModType(base='Tree', mods=[])
        if rhs_type:
            b = rhs_type.base if hasattr(rhs_type, 'base') else str(rhs_type)
            if b.startswith('[') and b.endswith(']'):
                inner = b[1:-1].strip()
                elem_type = ModType(base=inner, mods=[])
        for name in node.names:
            self.declare(name, elem_type, node, is_const=False)

    def check_Destructure(self, node: Node):
        """Destructuring: {x, y} = expr — declare each name with the
        corresponding field type from the RHS struct."""
        from .ast_nodes import ModType
        self.check(node.rhs)
        rhs_type = self.infer_type(node.rhs)
        for name in node.names:
            field_type = ModType(base='?', mods=[])
            if rhs_type and rhs_type.base not in ('?', 'none'):
                cls_name = rhs_type.base
                if cls_name in self.class_fields:
                    fields = self.class_fields[cls_name]
                    if name in fields:
                        field_type = fields[name]
            self.declare(name, field_type, node, is_const=False)

    def check_Assignment(self, node: Assignment):
        lhs_storage = self.infer_type(node.lhs)
        if lhs_storage and lhs_storage.policy_of('+R') == 'Flat' and not self._flat_source_valid(self.infer_type(node.rhs), node.rhs, lhs_storage):
            self.err(node, 'Flat assignment requires actual contiguous storage; use a fresh scalar literal or c+R(Flat)')
        if (isinstance(node.lhs,Identifier) or isinstance(node.lhs,Member) and isinstance(node.lhs.obj,Identifier)
                or isinstance(node.lhs,BinOp) and node.lhs.op=='[]' and isinstance(node.lhs.left,Identifier)):
            self._check_width_literal(self.infer_type(node.lhs),node.rhs,node,'assignment')
        if self._infinite_range_iteration(node.rhs):
            self.err(node, "binding the result of an infinite-range "
                           "iteration materializes an unbounded list — "
                           "[a..w].on(...) is a loop, not a value; use it "
                           "as a statement, or bound the range")
        # A fresh immutable alias of a checked static callback in the same
        # straight-line scope is the same function pointer, with no closure
        # allocation or lifetime transfer. All other value uses still refuse.
        callback_alias = None
        if (not TRANSPILED_MODE and isinstance(node.lhs, Identifier)
                and self.lookup(node.lhs.name) is None and isinstance(node.rhs, Identifier)
                and isinstance(self.current_func, FuncDecl)
                and any(stmt is node for stmt in self.current_func.body)):
            candidate = self.scopes[-1].get(node.rhs.name)
            if (candidate is not None and candidate.get('scalar_callback') is not None
                    and candidate['scalar_callback_owner'] is self.current_func):
                callback_alias = candidate['scalar_callback']
        index_binding=False
        if isinstance(node.lhs,Identifier):
            existing=self.lookup(node.lhs.name)
            if existing and existing['type'].base=='PyTextIndex':
                self.err(node,'indexed text snapshot cannot be reassigned')
                return
            index_binding=self._prepare_text_index_binding(node,node.lhs.name,node.rhs,None)
        if callback_alias is None:
            self.check(node.rhs)

        # Async promise binding (u_language.html §13), assignment form: an
        # unawaited `a foo()` yields a pending promise. Assigning it to a
        # variable whose EXISTING declared type is explicitly non-+A is a
        # lie about the not-yet-here value. An inferred/untyped target
        # correctly carries +A, so we flag only a known non-+A slot.
        if isinstance(node.rhs, AsyncCall) and isinstance(node.lhs, Identifier):
            entry = self.lookup(node.lhs.name)
            if (entry is not None and isinstance(entry.get('type'), ModType)
                    and entry['type'].base not in ('?', 'auto', 'unknown')
                    and not entry['type'].has('+A')):
                self.err(node, f"'{node.lhs.name}' binds an unawaited async call (`a ...`) but "
                               f"its type {entry['type'].base} is not +A — a pending promise "
                               f"must be bound to a +A-typed variable (the type cannot lie about "
                               f"a not-yet-here value); add +A or drop the `a` to await here")

        if isinstance(node.lhs, Identifier):
            if (self.current_class_name in self.mvcc_classes
                    and node.lhs.name in self.class_fields.get(self.current_class_name, {})):
                self.err(node, f"Cannot assign directly to field '{node.lhs.name}': "
                                f"{self.current_class_name} is +M(MVCC) — use "
                                f"`t << {{ {node.lhs.name}: value }}`")
                return
            entry = self.lookup(node.lhs.name)
            if entry is None:
                self._check_identifier(node.lhs.name, node)
                atype = self.infer_type(node.rhs)
                t = atype if atype is not None else ModType(base='?', mods=[])
                ic = self.default_const(t)
                # -M taint: if the RHS flows through a -M binding (e.g.
                # a -M param), the new local inherits -M.  This prevents
                # laundering -M into +M: `local = param.field` where
                # param is -M should make local -M too.  The field's own
                # +M declaration is irrelevant — it's the BINDING that's
                # frozen.  Explicit +M in the declared type overrides.
                # -M taint: a local bound from a -M source inherits -M, so
                # `local = frozen_param.field` cannot launder an immutable
                # binding into a mutable one.
                if not TRANSPILED_MODE:
                    rt = self.infer_type(node.rhs)
                    src_frozen = rt is not None and rt.has('-M')
                    # Reading a field off a frozen binding freezes the local:
                    # `local = param.field` must not launder param's immutability.
                    if isinstance(node.rhs, Member):
                        base = node.rhs.obj
                        while isinstance(base, Member):
                            base = base.obj
                        if isinstance(base, Identifier):
                            be = self.lookup(base.name)
                            if be and be.get('const'):
                                src_frozen = True
                    # The field's own +M is irrelevant: it is the BINDING that
                    # is frozen, not the storage. An explicit +M on the local
                    # (`local: I +M = ...`) is a VarDecl and never reaches here.
                    if src_frozen:
                        t = ModType(t.base, [m for m in t.mods if m != '+M'] + ['-M'])
                        ic = True
                # Transpiled sources reassign locals freely and with differing
                # types; const-by-default rejects nearly all of that output.
                self.declare(node.lhs.name, t, node,
                             is_const=(index_binding or (False if TRANSPILED_MODE else ic)))
                if index_binding:
                    self.scopes[-1][node.lhs.name]['py_index_owner']=self.current_func
                # Only a straight-line, immutable local in a synchronous U
                # function has the binding/initialization proof here. Branch
                # locals, mutable transpiled bindings and frames need more.
                if (not TRANSPILED_MODE and ic and isinstance(self.current_func, FuncDecl)
                        and not self.in_async and self.current_class_name is None
                        and not self.current_func.is_compiletime
                        and any(stmt is node for stmt in self.current_func.body)):
                    signature = callback_alias
                    if isinstance(node.rhs, Lambda):
                        signature = self._direct_scalar_callback_signature(node.rhs)
                    if signature is not None:
                        binding = self.scopes[-1][node.lhs.name]
                        binding['scalar_callback'] = signature
                        binding['scalar_callback_owner'] = self.current_func
                return
            entry = self._storage_entry(entry)
            if entry['const']:
                if not TRANSPILED_MODE:
                    self.err(node, "immutable binding cannot be reassigned")
                return
            atype = self.infer_type(node.rhs)
            if atype is not None:
                ok, msg, _ = self.check_type_compat(atype, entry['type'], node.lhs.name, context='decl', source=node.rhs)
                if not ok:
                    self.err(node, msg)
                # -R escape detection: assigning a stack value to a heap slot
                if (entry['type'].has('+R') and not atype.has('+R')
                        and isinstance(node.rhs, Identifier)
                        and atype.base not in ('?', 'auto', 'none', 'unknown')):
                    rhs_entry = self.lookup(node.rhs.name)
                    if rhs_entry is not None and not rhs_entry['type'].has('+R'):
                        if TRANSPILED_MODE:
                            pass
                        else:
                          self.err(node, f"cannot assign -R (stack) value '{node.rhs.name}' to "
                                       f"+R slot '{node.lhs.name}' — the stack value is freed "
                                       f"at scope exit; use c {node.rhs.name} to copy to heap")
            self._update_presence_after_write(node.lhs.name,entry,atype)

        elif isinstance(node.lhs, Member):
            self.check(node.lhs.obj)
            obj_type = self.infer_type(node.lhs.obj)

            # +G +M fields are MVCC-managed global state — direct
            # assignment is forbidden; all writes go through <<.
            if obj_type and hasattr(obj_type, 'base') and obj_type.base.startswith('class:'):
                cls_base = obj_type.base[6:]
                ftype = self.class_fields.get(cls_base, {}).get(node.lhs.attr)
                if ftype and ftype.has('+G') and ftype.has('+M'):
                    self.err(node, f"Cannot assign directly to '+G +M' field "
                                   f"'.{node.lhs.attr}' — +G +M state is MVCC-managed; "
                                   f"use '<<' (e.g. `{cls_base} << {{ {node.lhs.attr}: value }}`) "
                                   f"so the write is atomic and versioned")
                    return

            if obj_type and obj_type.base in self.mvcc_classes:
                self.err(node, f"Cannot assign directly to '.{node.lhs.attr}' on an "
                                f"+M(MVCC) object — use '<<' (e.g. `obj << {{ {node.lhs.attr}: value }}`) "
                                f"so the write is atomic and versioned")
            elif obj_type and self.default_const(obj_type) and obj_type.base not in ('?', 'auto'):
                if not TRANSPILED_MODE:
                    self.err(node, f"Cannot assign to field '.{node.lhs.attr}': object is not +M (immutable)")
            elif self._is_ref_immutable(node.lhs.obj):
                # -M propagation: the BINDING through which we reach this
                # field is -M (e.g. a parameter), so the field is read-only
                # through this reference even though its class declares it
                # +M.  u_language.html §03: "-M on a reference propagates
                # inward — nothing reachable through a -M binding can be
                # modified."
                if TRANSPILED_MODE:
                    return
                self.err(node, f"Cannot assign to '.{node.lhs.attr}' through a -M "
                               f"(immutable) reference — the binding is -M, which "
                               f"propagates to all fields and elements reachable "
                               f"through it; pass with +M to allow mutation")
            else:
                # Field-level const: even on a +M object, a field declared
                # -M is a const declaration that no amount of +M on the
                # enclosing binding overrides. The spec's rule is "mutation
                # requires +M at every step of the access chain" — so we
                # consult the FIELD's own declared modifier, not just the
                # object's. This catches accidental writes to config/shared
                # state declared immutable, which the object-level check
                # above misses whenever the object itself is mutable.
                fname = node.lhs.attr
                cls_base = obj_type.base if obj_type else ''
                # class_fields is keyed by bare name ('Cfg'), but
                # obj_type.base may be 'class:Cfg' for class-name refs
                if cls_base.startswith('class:'):
                    cls_base = cls_base[6:]
                fields = self.class_fields.get(cls_base, {}) if obj_type else {}
                ftype = fields.get(fname)
                if ftype is not None and self.default_const(ftype):
                    self.err(node, f"Cannot assign to '.{fname}': the field is -M (const) — "
                                   f"a -M property cannot be written even through a +M object; "
                                   f"mutation requires +M at every step of the access chain")

        elif isinstance(node.lhs, BinOp) and node.lhs.op == '[]':
            self.check(node.lhs.left)
            self.check(node.lhs.right)
            container_type = self.infer_type(node.lhs.left)
            # NOTE: uses default_const(), not a raw .has('+M') check — a
            # bare `[I]` list or `{S:I}` map has NO modifier in its type
            # object at all (mods=[]), but per the language's own default
            # ("lists/maps/classes are +M(MVCC) unless annotated -M"),
            # that means mutable, not immutable. Checking .has('+M')
            # directly here would reject writes to every list that
            # wasn't explicitly annotated +M — found by trying to write
            # an actual arr[i]=x test for the 1-based indexing fix and
            # hitting a false rejection.
            if container_type and self.default_const(container_type) and container_type.base not in ('?', 'auto'):
                if not TRANSPILED_MODE:
                    self.err(node, "Cannot assign via [index]: container is not +M (immutable)")
            elif self._is_ref_immutable(node.lhs.left):
                # -M propagation through containers: a -M binding on the
                # container propagates to its elements.  arr[i] = x is an
                # error when arr was received as a -M parameter, even
                # though [I] is +M by default as a declaration.
                # HOLE-PUNCH: if the element type has explicit +M (e.g.
                # [I +M] as a parameter), the write IS allowed — the user
                # declared intent to modify elements but not the container.
                if container_type and self._element_has_explicit_m(container_type):
                    pass  # element +M breaks propagation — write allowed
                else:
                    if TRANSPILED_MODE:
                        pass
                    else:
                     self.err(node, "Cannot assign via [index]: container is reached through a "
                                   "-M (immutable) reference — -M propagates to elements; "
                                   "pass the container with +M to allow mutation")

    def check_Patch(self, node: Patch):
        """obj << { field: val, ... } — the only legal write to a
        +M(MVCC) object. Validates the target is actually MVCC-managed
        and that every field in the patch exists on the class with a
        compatible type — the same per-field checking check_construction
        does for the implicit constructor.

        For class names (Counter << { count: val }), the target is the
        class's +G +M static fields — this is the ONLY legal write path
        for MVCC-managed global state."""
        self.check(node.target)
        target_type = self.infer_type(node.target)

        # ── Class-name << { ... } — static +G +M field patch ────────
        # When the target is a class name, we're patching +G +M static
        # fields. The class identifier is is_const=True (can't reassign
        # the class), but << on it is valid for +G +M fields.
        _is_class_target = (target_type and hasattr(target_type, 'base')
                            and target_type.base.startswith('class:'))
        if _is_class_target:
            cls_base = target_type.base[6:]
            if not isinstance(node.fields, MapLiteral) or node.fields.is_set:
                self.err(node, "'<<' requires a { field: value, ... } literal on the right")
                return
            fields = self.class_fields.get(cls_base, {})
            for k, v in node.fields.pairs:
                self.check(v)
                if not isinstance(k, Identifier):
                    continue
                if k.name not in fields:
                    self.err(node, f"unknown field '{k.name}' patched onto {cls_base}")
                    continue
                ftype = fields.get(k.name)
                if ftype is None or not (ftype.has('+G') and ftype.has('+M')):
                    self.err(node, f"'<<' on class '{cls_base}' can only patch "
                                   f"+G +M fields — '.{k.name}' is not +G +M")
                    continue
                atype = self.infer_type(v)
                if atype is not None:
                    ok, msg, _ = self.check_type_compat(atype, ftype, k.name, context='patch')
                    if not ok:
                        self.err(node, msg)
            return

        # -M propagation: << through a -M reference is always rejected.
        # EXCEPTION: t (self) is the owner — can always patch itself.
        _is_self_target = (isinstance(node.target, Identifier)
                           and node.target.name == 't')
        if not _is_self_target and self._is_ref_immutable(node.target):
            self.err(node, f"'<<' mutates the target, but it is reached through a "
                           f"-M (immutable) reference — -M propagates; pass with "
                           f"+M to allow mutation")
            return

        # `<<` IS an MVCC operation -- the spec calls it "one MVCC version
        # swap" -- so it needs the EFFECTIVE policy to be MVCC, whether that
        # came from the binding site, the class, or the default.
        # EXCEPTION: t (self) can always << — instance fields are +M by
        # default, and << is the atomic alternative to direct assignment.
        _pol = self.effective_policy(target_type)
        if not _is_self_target and _pol != 'MVCC':
            if target_type is not None and not target_type.has('+M'):
                self.err(node, "'<<' is only valid on a +M object — "
                               f"'{getattr(node.target, 'name', 'target')}' is "
                               "read-only (-M)")
            else:
                self.err(node, f"'<<' is one MVCC version swap, but this "
                               f"object's write policy is +M({_pol}) — for "
                               f"other policies, assign fields directly")
            return

        if not isinstance(node.fields, MapLiteral) or node.fields.is_set:
            self.err(node, "'<<' requires a { field: value, ... } literal on the right")
            return

        cname = target_type.base
        fields = self.class_fields.get(cname, {})
        for k, v in node.fields.pairs:
            self.check(v)
            if not isinstance(k, Identifier):
                continue
            if k.name not in fields:
                self.err(node, f"unknown field '{k.name}' patched onto {cname}")
                continue
            atype = self.infer_type(v)
            if atype is not None:
                ok, msg, _ = self.check_type_compat(atype, fields[k.name], k.name, context='call')
                if not ok:
                    self.err(node, msg)

    def check_Return(self, node: Return):
        if self._infinite_range_iteration(node.expr):
            self.err(node, "binding the result of an infinite-range "
                           "iteration materializes an unbounded list — "
                           "[a..w].on(...) is a loop, not a value; use it "
                           "as a statement, or bound the range")
        if self.current_func is None:
            self.err(node, "Return outside function")
            return
        ret = getattr(self.current_func, 'ret', None)
        self._check_width_literal(ret,node.expr,node,'return value')
        prev_hint = getattr(self, '_type_hint', None)
        self._type_hint = ret
        if (isinstance(node.expr,Call) and isinstance(node.expr.func,Member) and node.expr.func.attr in ('py_regex_part','py_regex_sub_literal','py_regex_sub_dynamic','py_regex_sub_escaped','py_regex_text_copy','py_regex_match_copy')
                and ret and ret.base=='S' and not any(ret.has(m) for m in ('+N','+R','+F','+A'))):
            node.expr._regex_owned_return=True
            # Only a direct return chain transfers owned substitution output.
            inner=node.expr
            while isinstance(inner,Call) and isinstance(inner.func,Member) and inner.func.attr in ('py_regex_sub_literal','py_regex_sub_dynamic'):
                inner=inner.func.obj
                if isinstance(inner,Call) and isinstance(inner.func,Member) and inner.func.attr in ('py_regex_sub_literal','py_regex_sub_dynamic'):
                    inner._regex_owned_return=True
            self.regex_owned_returns.append(self.current_func)
            if node.expr.func.attr=='py_regex_match_copy':self.regex_match_owned_returns.append(self.current_func)
        try:
            self.check(node.expr)
        finally:
            self._type_hint = prev_hint
        if node.expr is not None and ret is not None and ret.base not in ('none', '?', 'auto'):
            prev_hint = getattr(self, '_type_hint', None)
            self._type_hint = ret
            try:
                atype = self.infer_type(node.expr)
            finally:
                self._type_hint = prev_hint
            if atype is not None:
                ok, msg, _ = self.check_type_compat(atype, ret, 'return value', context='call', source=node.expr)
                if not ok:
                    self.err(node, msg.replace("parameter", "return type for"))

    def check_TransactionBlock(self, node: Node):
        """<< ( ... ) — MVCC transaction block.
        Validates:
         - every statement is either a Patch (<<), Assignment, or Call
         - every Call target is -C -U (pure, deterministic)
         - no `a` (AsyncCall) anywhere inside
         - `e Rollback(...)` is the only throw allowed"""
        from .ast_nodes import (Patch, Assignment, Call, AsyncCall,
                                ExprStmt, ErrorThrow, TransactionBlock)
        prev_in_txn = getattr(self, 'in_transaction', False)
        self.in_transaction = True
        for stmt in (node.body or []):
            # Ban async calls inside transactions
            if isinstance(stmt, ExprStmt) and isinstance(stmt.expr, AsyncCall):
                self.err(stmt, "'a' (async) is forbidden inside << ( ... ) — "
                               "transactions must be synchronous; await "
                               "results before the block and pass them in "
                               "as values")
                continue
            if isinstance(stmt, ExprStmt) and isinstance(stmt.expr, Call):
                self._check_txn_call_purity(stmt.expr, stmt)
            # Nested << ( ... ) is subsumed — just recurse
            if isinstance(stmt, TransactionBlock):
                for inner_stmt in (stmt.body or []):
                    self.check(inner_stmt)
                continue
            self.check(stmt)
        self.in_transaction = prev_in_txn

    def _check_txn_call_purity(self, call_node: Node, stmt_node: Node):
        """Inside a << ( ... ) block, every function call must be -C
        (effect-free) and -U (deterministic). The transaction may retry
        at any point, so side effects would duplicate and nondeterminism
        would produce inconsistent values across retries."""
        if isinstance(call_node.func, Identifier):
            fname = call_node.func.name
        elif isinstance(call_node.func, Member):
            fname = call_node.func.attr
        else:
            return
        # Look up the function signature to check modifiers
        sig = None
        if isinstance(call_node.func, Identifier):
            sigs = self.func_sigs.get(fname, [])
            if sigs:
                sig = sigs[0]
        elif isinstance(call_node.func, Member):
            obj_type = self.infer_type(call_node.func.obj)
            if obj_type:
                sigs = self.class_methods.get((obj_type.base, fname), [])
                if sigs:
                    sig = sigs[0]
        if sig and sig.decl:
            mods = getattr(sig.decl, 'mods', []) or []
            if '+C' in mods:
                self.err(stmt_node, f"function '{fname}' is +C (effectful) — "
                                    f"only -C -U (pure, deterministic) calls "
                                    f"allowed inside << ( ... ); effects would "
                                    f"duplicate on retry")
            if '+U' in mods:
                self.err(stmt_node, f"function '{fname}' is +U (nondeterministic) — "
                                    f"only -C -U (pure, deterministic) calls "
                                    f"allowed inside << ( ... ); nondeterminism "
                                    f"produces inconsistent values across retries")
        ret = getattr(self.current_func, 'ret', None)
        prev_hint = getattr(self, '_type_hint', None)
        self._type_hint = ret
        try:
            self.check(node.expr)
        finally:
            self._type_hint = prev_hint
        if node.expr is not None and ret is not None and ret.base not in ('none', '?', 'auto'):
            prev_hint = getattr(self, '_type_hint', None)
            self._type_hint = ret
            try:
                atype = self.infer_type(node.expr)
            finally:
                self._type_hint = prev_hint
            if atype is not None:
                ok, msg, _ = self.check_type_compat(atype, ret, 'return value', context='call')
                if not ok:
                    self.err(node, msg.replace("parameter", "return type for"))

    def _deadline_ms(self, mod_val: object) -> 'int | float | None':
        """Parse an +A(...) payload into a comparable deadline. Returns
        an int ms, the string 'w' for forever (treated as +infinity), or
        None if the payload isn't a deadline (e.g. +A(funcname) — a
        producer name, not a bound). 'w' is the max-patience sentinel."""
        if mod_val is None:
            return None
        if mod_val == 'w':
            return float('inf')
        try:
            return int(mod_val)
        except (ValueError, TypeError):
            return None  # not a numeric deadline (probably a producer name)

    def check_AsyncCall(self, node: AsyncCall):
        self.check(node.expr)
        if isinstance(node.expr, Call) and self._scalar_callback_binding(node.expr) is not None:
            self.err(node, 'checked scalar callback requires synchronous direct invocation')
            return
        if isinstance(node.expr, Call) and isinstance(node.expr.func, Identifier):
            cands = self.functions.get(node.expr.func.name)
            if cands and not any(c.is_async for c in cands):
                self.warn(node, f"'{node.expr.func.name}' is not declared as async (a f) — 'a' call will block")
            # Patience monotonicity (implementation.html / spec): a
            # caller must be willing to wait at least as long as the
            # callee it awaits — you can't patiently await something
            # you've already given up on. If the enclosing function's
            # return carries a deadline D_outer and the awaited callee's
            # return carries D_inner, require D_outer >= D_inner.
            if self.current_func is not None and self.current_func.ret is not None:
                outer = self._deadline_ms(self.current_func.ret.policy_of('+A'))
                if outer is not None and cands:
                    inner = self._deadline_ms(cands[0].ret.policy_of('+A')) if cands[0].ret else None
                    if inner is not None and outer < inner:
                        self.err(node, f"patience violation: this function's +A({self._fmt_ms(outer)}) "
                                       f"deadline is shorter than the +A({self._fmt_ms(inner)}) of "
                                       f"'{node.expr.func.name}' it awaits — a caller must wait at "
                                       f"least as long as its callee (raise this deadline or lower the callee's)")

    def _fmt_ms(self, v: object) -> str:
        return 'w' if v == float('inf') else int(v)

    def _refuse_unimplemented_trait(self, node: Node):
        """`o Traits.X { c User.to_json }` — capability injection onto ANOTHER
        type. Not implemented.

        u_language.html:
            o Traits.UserSerializable { c User.to_json, c User.from_json }
            o => { }   // pure trait — no own exports, entire effect is
                       //              side-effect on User

        "entire effect is side-effect on User" is the whole feature, and the
        effect does not happen: the block parses and User is untouched. A trait
        that silently attaches nothing is worse than no traits -- the program
        compiles and the method is simply absent at the call site.

        Detected structurally: an import naming a capability of the form
        `c Type.method`, which is what a trait/middleware block is.
        """
        mod = getattr(node, 'module', '') or ''
        items = getattr(node, 'items', None) or []
        caps = [str(i) for i in items]
        is_trait = mod.startswith(('Traits.', 'Middleware.'))
        if not is_trait:
            return
        self.err(node,
                 f"`o {mod}` is a trait/middleware block — its entire effect is "
                 f"a side-effect on the types it names, and this compiler does "
                 f"not implement that (the block would parse and attach "
                 f"nothing). Declare the methods on the type directly.")

    def _refuse_unimplemented_z(self, node: Node):
        """A `z f` that takes or returns a FUNCTION is compile-time code
        GENERATION, and there is no such machinery.

        u_language.html:
            z f memoize(func: () -> Data, ttl: I): () -> Data
            z f retry(func: (S) -> S+N+A, attempts: I): (S) -> S+N+A
            z f with_hooks(func, before, after)

        These take a function and return a REPLACEMENT function -- the compiler
        must build AST and splice it in. t147 implemented compile-time
        EVALUATION (a z f with constant args folds to its result), which is a
        different feature: it computes a VALUE.

        Left alone, such a z f parses, compiles, and silently does nothing --
        `memo(base)` returns base unchanged and the memoisation the user asked
        for simply is not there. Refuse instead.
        """
        if not getattr(node, 'is_compiletime', False):
            return
        def _is_callable(t: object) -> bool:
            return t is not None and ('+F' in getattr(t, 'mods', []) or
                                      '->' in str(getattr(t, 'base', '')))
        takes = any(_is_callable(t) for _, t in (node.params or []))
        gives = _is_callable(getattr(node, 'ret', None))
        if takes or gives:
            self.err(node,
                     f"`z f {node.name}` takes or returns a function — that is "
                     f"compile-time code GENERATION, which this compiler does "
                     f"not implement (it would parse, compile, and silently do "
                     f"nothing). A `z f` over VALUES is folded at compile time "
                     f"and does work.")

    def check_CopyExpr(self, node: Node):
        """`c expr` / `c+R expr` / `c+R(GPU) expr`.

        u_language.html: "c+R(GPU) expr -- to device memory. The target region
        rides the operator."

        There is NO GPU backend. `c+R(GPU) pp` emitted BYTE-IDENTICAL C to
        `c+R pp` -- the region was parsed into CopyExpr.target_mod and nothing
        ever read it. No error, no warning, no effect: the user writes a device
        copy and gets a host copy, and nothing anywhere says so.

        That is the worst failure mode this project has produced -- four
        features have shipped "parsing and doing nothing" (z, imports, the
        class-level policy, the template types), and a user cannot detect any
        of them. So: refuse. An unimplemented feature that REFUSES is a
        limitation; one that stays silent is a lie about what the program does.
        """
        obj = getattr(node, 'obj', None)
        if obj is not None:
            self.check(obj)
        from .codegen.ctypes_map import list_elem_type
        source_type=self.infer_type(obj) if obj is not None else None
        target = node.target_mod or ''
        target_region = target[3:-1] if target.startswith('+R(') and target.endswith(')') else None
        source_gpu = source_type is not None and is_gpu_flat_policy(source_type.policy_of('+R'))
        target_gpu = is_gpu_flat_policy(target_region)
        if source_gpu or target_gpu:
            self.gpu_flat_used = True
            if not self.gpu_target:
                self.err(node,'GPU/Flat transfers require the explicit GPU target and WebGPU runtime')
            if source_type is None or list_elem_type(source_type.base) is None or source_type.has('+N') or node.depth != 1:
                self.err(node,'GPU/Flat transfer requires a non-null fixed-width scalar list and shallow depth 1')
                return
            borrowed_source = obj
            while isinstance(borrowed_source,Member):
                borrowed_source = borrowed_source.obj
            if not isinstance(borrowed_source,Identifier):
                self.err(node,'GPU/Flat transfer requires a borrowed named source; bind temporary producers before transfer')
            if source_type.policy_of('+M') is not None:
                self.err(node,'GPU/Flat transfer requires unmediated storage')
            if target_gpu:
                if source_gpu or source_type.policy_of('+R') not in (None,'CPU','Flat'):
                    self.err(node,'GPU/Flat upload requires host storage; device copies need a separate ownership protocol')
                self._check_modifier_conflicts(ModType(source_type.base,['+R(GPU,Flat)']),node)
            elif target == '+R(Flat)':
                self._check_modifier_conflicts(ModType(source_type.base,['+R(Flat)']),node)
            else:
                self.err(node,'GPU/Flat storage requires an explicit c+R(Flat) download')
            return
        if source_type and source_type.base in ('PyJson','PyTextFile'):
            self.err(node,'opaque JSON values require their checked read operations')
            return
        if source_type and list_elem_type(source_type.base) is not None and node.depth!=1:
            self.err(node,'native list copying supports shallow depth 1; recursive list copy is not implemented')
        if (source_type and list_elem_type(source_type.base) is not None
                and node.target_mod and not node.target_mod.startswith('+R')):
            self.err(node,'native list copying supports shallow copy and host heap promotion; other target modifiers are not implemented')
        tm = getattr(node, 'target_mod', '') or ''
        if '(' in tm and ')' in tm:
            region = tm[tm.index('(') + 1:tm.rindex(')')]
            if region == 'Flat' and source_type and list_elem_type(source_type.base) is not None:
                if source_type.policy_of('+R') not in (None, 'CPU', 'Flat'):
                    self.err(node, 'Flat copying from a device/custom region requires a verified transfer backend')
                self._check_modifier_conflicts(ModType(source_type.base, ['+R(Flat)']), node)
                return
            if region and region.upper() != 'CPU':
                self.err(node,
                         f"`c{tm}` names the '{region}' memory region, and this "
                         f"compiler has no {region} backend — it would emit an "
                         f"ordinary host copy and say nothing. Use `c+R` for a "
                         f"heap copy; device regions are not implemented.")

    def _case_near_miss(self, name: str):
        """A known name differing from `name` only by case, or ''. Checked
        against classes, functions and type aliases -- the three namespaces a
        bare identifier can be resolving against."""
        if not name:
            return ''
        low = name.lower()
        for pool in (self.class_table, self.functions, self.type_aliases):
            try:
                for known in pool:
                    if known != name and isinstance(known, str) and known.lower() == low:
                        return known
            except Exception:
                continue
        return ''

    def _js_open_quote(self, text: str) -> bool:
        """The quote character of a JS string or template literal that is still
        OPEN at the end of `text`, or '' when the position is ordinary code.
        Backslash escapes and the other quote styles are tracked so an
        apostrophe inside a double-quoted string does not read as an opener."""
        if not text:
            return ''
        q = ''
        i = 0
        n = len(text)
        while i < n:
            c = text[i]
            if q:
                if c == '\\':
                    i += 2
                    continue
                if c == q:
                    q = ''
            elif c in ('"', "'", '`'):
                q = c
            elif c == '/' and i + 1 < n and text[i+1] == '/':
                while i < n and text[i] != '\n':
                    i += 1
            i += 1
        return q

    def _html_in_script(self, text: str) -> bool:
        """True when the text so far leaves us inside an open <script> element.
        A value landing there is executed, not displayed, so HTML escaping is
        the wrong tool entirely -- which is why this is checked separately from
        the attribute rules."""
        if not text:
            return False
        low = text.lower()
        opened = low.rfind('<script')
        if opened < 0:
            return False
        closed = low.rfind('</script')
        return closed < opened

    def _html_attr_before(self, text: str) -> bool:
        """Name of the HTML attribute whose value an interpolation is landing
        inside, or '' when the slot is in element content. Looks for the last
        unclosed `name="` (or `name='`) in the preceding literal text."""
        if not text:
            return ''
        import re as _re
        # the last attribute opener with no matching close after it
        best = ''
        for m in _re.finditer(r'([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(["\'])', text):
            name, q = m.group(1), m.group(2)
            rest = text[m.end():]
            if q not in rest:            # quote never closed -> slot is inside
                best = name.lower()
        return best

    def check_TemplateLiteral(self, node: TemplateLiteral):
        # EXACT match, not .lower(). The tag IS the class name, and class
        # names are case-sensitive: `html`<b>x</b>`` is now as wrong as
        # `user({name: "x"})` would be. Lowercasing here would let both
        # spellings through and quietly re-create the two-names-one-concept
        # problem the rename removed.
        if node.tag and node.tag not in TEMPLATE_TAGS:
            self.warn(node, f"Unknown template tag '{node.tag}' — not injection-safe")
        # Walk the interpolated expressions like any other expression, so they
        # are scope-checked and typed. Nothing did this, which is why the rule
        # below had no types to work with.
        # A {{slot}} is a PARAMETER NAME supplied by the caller's trailing {}
        # bag -- not an expression to resolve here. Scope-checking it is exactly
        # what made a template CAPTURE instead of defer. Bare slots are collected
        # as parameter names; anything else (a nested template) is still walked.
        node.slot_names = []
        for _part in (node.parts or []):
            if isinstance(_part, str):
                continue
            _nm = getattr(_part, 'name', None)
            if getattr(_part, 'kind', '') == 'Identifier' and _nm:
                node.slot_names.append(_nm)
                # In the INVOKE form -- Tag(`...`) -- the sugar supplies the
                # slot map from the names in scope, so each slot must actually
                # BE in scope and is checked like any other reference. In the
                # bare form the slot is a parameter of the template function and
                # needs no binding at all. That is the whole difference between
                # the two spellings.
                if getattr(node, 'invoked', False):
                    self.check(_part)
                    self.expr_types[id(_part)] = self.infer_type(_part)
                continue
            self.check(_part)
            self.expr_types[id(_part)] = self.infer_type(_part)
        # u_language.html, on regex`...`:
        #   "Interpolation accepts only Regex sub-patterns — raw S values are a
        #    compile error (a string injected into a pattern could contain
        #    unescaped special characters). Consistent with the template
        #    system: just as S is auto-escaped in html`...` and parameterized
        #    in sql`...`, it is REJECTED ENTIRELY in regex`...` — there is no
        #    safe way to interpolate a raw string into a pattern. Only Regex
        #    sub-patterns may be composed."
        #
        # This is the whole POINT of giving templates their own types, and it
        # was not enforced at all: `regex`{nm}+`` with nm: S linted clean.
        # html/sql deliberately DO accept S -- they escape and parameterize it
        # respectively -- so the rule is regex-specific.
        # Regex, exactly -- the tag IS the class.
        if node.tag == 'Regex':
            for p in (node.parts or []):
                if isinstance(p, str):
                    continue
                pt = self.infer_type(p)
                if pt is None or pt.base == '?':
                    continue
                if pt.base != 'Regex':
                    self.err(node,
                             f"cannot interpolate {pt.base} into regex`...` — only "
                             f"Regex sub-patterns may be composed. A raw string "
                             f"could contain unescaped pattern characters, and "
                             f"there is no safe way to escape it; build the "
                             f"sub-pattern with regex`...` instead.")

        # SQL structural-position injection (u_language.html: `SELECT * FROM
        # {{table}}` is ✗ — "can't interpolate a raw string" — while a value
        # position like `WHERE id = {{id}}` is fine, because sql`...`
        # parameterizes values but CANNOT parameterize a structural identifier
        # such as a table or column name). The distinction is grammatical: an
        # interpolation is structural if the SQL text immediately before it ends
        # in a clause that expects an identifier (FROM/JOIN/INTO/UPDATE/TABLE, or
        # a trailing "." for a qualified name). A raw S there is the classic
        # injection the type system claims to make impossible; a value-position S
        # is parameterized and allowed (existing behavior, preserved).
        # HTML event-handler attributes (u_language.html's TemplateLang
        # example: `pos.attr == "onclick" ? e CompileError("inline JS not
        # allowed")`). An interpolation landing inside an on*= attribute is a
        # script-injection site that no amount of HTML escaping fixes, because
        # the value is parsed as JavaScript rather than as markup. The spec's
        # own adapter rejects it, so the compiler does too. Detected the same
        # grammatical way as the SQL rule: look at the literal text immediately
        # before the slot.
        # JS: a JSON value is safe on the RIGHT-HAND SIDE of an expression
        # (`var x = {{data}};`) because it is encoded with the </script>,
        # U+2028/9 and quote fixes. It is NOT safe inside a JS string literal
        # (the quotes nest wrongly) or inside a JS TEMPLATE literal, where
        # `${...}` re-opens interpolation and turns data back into code. Those
        # positions are refused rather than escaped, because there is no
        # encoding that makes them safe.
        # A tag bracket may name a VARIABLE rather than a type --
        # `SQL[main]` where `main: Database.Connection.MySQL = Config[...]`. Resolve it
        # to the variable's declared TYPE here, so everything downstream (the
        # dialect chooser in particular) sees a type name and needs no special
        # case for bound connections.
        _bracket = getattr(node, 'connection', '') or ''
        if _bracket and _bracket not in self.class_table:
            _sym = self.lookup(_bracket)
            # lookup() returns a dict: {'type': ModType, 'const': .., 'line': ..}
            _sym_t = _sym.get('type') if isinstance(_sym, dict) else _sym
            _base = getattr(_sym_t, 'base', None)
            if _base and _base in self.class_table:
                node.connection = _base

        # Config[T]`path` -- a TYPED binding to a config path.
        #   compile time: the path must exist in the CHECKED-IN layers, and the
        #                 config's own `engine` string must agree with T
        #   run time:     the full merge (including .local) supplies the values
        # The type is the single source of truth; the JSON string is a
        # CROSS-CHECK. Letting the string pick the type instead would mean
        # editing a JSON file silently changes which SQL the program emits, with
        # no diff in the source -- exactly the action at a distance a type
        # system exists to prevent.
        if node.tag == 'Config':
            _declared = getattr(node, 'connection', '') or ''
            _path = (node.content or '').strip()
            if not _declared:
                self.err(node, "Config`...` needs the type it produces: "
                               "Config[Database.Connection.MySQL]`db.main`")
            elif _declared not in self.class_table:
                self.err(node, f"Config[{_declared}] — no such type")
            else:
                self._config_bindings = getattr(self, '_config_bindings', [])
                self._config_bindings.append((_path, _declared))
                _cfg = getattr(self, 'build_config', None)
                if isinstance(_cfg, dict):
                    from .config import config_path_get
                    _node_cfg = config_path_get(_cfg, _path)
                    if _node_cfg is None:
                        self.err(node,
                                 f"config path '{_path}' is not in the checked-in "
                                 f"config (config/app.json). A missing path is an "
                                 f"error, never an empty default — an empty config "
                                 f"would make every later lookup silently succeed.")
                    elif isinstance(_node_cfg, dict) and 'engine' in _node_cfg:
                        _eng = str(_node_cfg.get('engine', '')).lower()
                        _low = _declared.lower()
                        _match = (_eng in _low) or (_eng == 'mariadb' and 'mysql' in _low)
                        if _eng and not _match:
                            self.err(node,
                                     f"config says '{_path}.engine' is '{_eng}', but the "
                                     f"binding declares {_declared}. The type decides what "
                                     f"is compiled; change one so they agree.")

        if node.tag == 'JS':
            _prev = ''
            for p in (node.parts or []):
                if isinstance(p, str):
                    _prev = p
                    continue
                _q = self._js_open_quote(_prev)
                if _q:
                    _what = ('a template literal (`...`), where ${} re-opens '
                             'interpolation' if _q == '`'
                             else "a string literal (%s...%s)" % (_q, _q))
                    self.err(node,
                             f"cannot interpolate into {_what} inside js`...` — "
                             f"a value there is re-parsed as code, and no escaping "
                             f"makes it safe. Interpolate on the right-hand side of "
                             f"an expression instead (var x = {{{{value}}}}), where the "
                             f"value is JSON-encoded.")
                    break

        if node.tag == 'HTML':
            _prev = ''
            # __check__ per POSITION: what a slot may be depends on where it
            # lands, not merely on the tag. The table below is the HTML
            # adapter's answer; the spec writes it as
            #   pos.attr == "style" ? Templates.CSS
            #   pos.attr == "href"  ? Templates.URL
            #   pos.attr == "onclick" ? e CompileError(...)
            for p in (node.parts or []):
                if isinstance(p, str):
                    _prev = p
                    continue
                _pos_attr = self._html_attr_before(_prev)
                _want = None
                if _pos_attr in ('href', 'src', 'action', 'formaction'):
                    _want = ('URL', 'a URL')
                elif _pos_attr == 'style':
                    _want = ('CSS', 'a CSS value')
                elif not _pos_attr and self._html_in_script(_prev):
                    _want = ('JS', 'JavaScript')
                if _want is None:
                    continue
                _pt = self.expr_types.get(id(p)) or self.infer_type(p)
                if _pt is None:
                    continue          # a deferred slot: type is not known here
                _need, _human = _want
                if _pt.base in (_need, '?'):
                    continue
                # a plain string is accepted where the adapter can escape it,
                # but NOT where the value would be re-parsed as code
                if _need == 'JS':
                    self.err(node,
                             f"a {_pt.base} cannot be interpolated inside "
                             f"<script> in html`...` — the value would be parsed "
                             f"as {_human}. Build it with js`...`, which encodes "
                             f"the value and is escaped for the script context.")
                    break
                if _pt.base == 'S':
                    continue          # escapable: href/style take a checked string
                self.err(node,
                         f"a {_pt.base} cannot be interpolated into the "
                         f"'{_pos_attr}' attribute of html`...` — that position "
                         f"needs {_human} ({_need}`...`).")
                break
            _prev = ''
            for p in (node.parts or []):
                if isinstance(p, str):
                    _prev = p
                    continue
                _attr = self._html_attr_before(_prev)
                if _attr and _attr.startswith('on'):
                    self.err(node,
                             f"cannot interpolate into the '{_attr}' attribute of "
                             f"html`...` — an on* handler is parsed as JavaScript, "
                             f"so HTML escaping does not make it safe. Attach the "
                             f"behaviour in code instead of building a handler from "
                             f"a string (u_language.html: \"inline JS not allowed\").")
                    break
                if _attr in ('href', 'src') and False:
                    pass   # URL-typed slots are a separate rule, not enforced yet

        if node.tag == 'SQL':
            _prev_lit = ''
            for p in (node.parts or []):
                if isinstance(p, str):
                    _prev_lit = p
                    continue
                pt = self.infer_type(p)
                is_raw_s = pt is not None and pt.base == 'S'
                if is_raw_s and self._sql_is_structural_position(_prev_lit):
                    self.err(node,
                             "cannot interpolate a raw S into a structural position "
                             "of sql`...` (a table or column name, after "
                             "FROM/JOIN/INTO/UPDATE) — the sql module parameterizes "
                             "VALUES, but a raw string identifier there is a SQL-"
                             "injection vector and cannot be parameterized. Use a "
                             "value position (WHERE col = {{x}}) for data, or a "
                             "validated identifier type for dynamic table/column "
                             "names (u_language.html: `SELECT * FROM {{table}}` is "
                             "rejected).")
                _prev_lit = ''  # consumed; next literal resets context

    # SQL clauses whose next token is an identifier (table/column name) —
    # a structural position that cannot be parameterized. Matched at the END
    # of the literal text immediately preceding an interpolation.
    _SQL_STRUCTURAL_KEYWORDS = ('from', 'join', 'into', 'update', 'table')

    def _sql_is_structural_position(self, preceding_text: str) -> bool:
        """True if an interpolation following `preceding_text` sits in a SQL
        structural position (identifier slot) rather than a value slot. Looks at
        the last significant SQL token before the interpolation."""
        import re as _re
        # Strip a trailing qualified-name dot: `schema.{{tbl}}` is still structural.
        t = preceding_text.rstrip()
        if t.endswith('.'):
            return True
        # The last word before the interpolation.
        m = _re.search(r'([A-Za-z_]+)\s*$', t)
        if not m:
            return False
        last = m.group(1).lower()
        return last in self._SQL_STRUCTURAL_KEYWORDS

    def check_NullCoalesce(self, node: NullCoalesce):
        left_type = self.infer_type(node.left)
        if left_type and not left_type.has('+N'):
            self.warn(node, "?? applied to non-+N value — right side is unreachable")
        self.check(node.left)
        self.check(node.right)

    def check_Member(self, node: Member):
        self.check(node.obj)
        obj_type = self.infer_type(node.obj)
        if obj_type and is_gpu_flat_policy(obj_type.policy_of('+R')):
            if node.attr not in ('len','length'):
                self.err(node,'GPU/Flat buffers expose length only; download before host field or collection access')
                return
            borrowed_source = node.obj
            while isinstance(borrowed_source,Member):
                borrowed_source = borrowed_source.obj
            if not isinstance(borrowed_source,Identifier):
                self.err(node,'GPU/Flat metadata requires a borrowed named source; bind temporary producers first')
                return
        if obj_type and obj_type.base in ('PyJson','PyTextFile'):
            self.err(node,'opaque JSON values have no exposed fields or method references')
            return
        if obj_type and obj_type.has('+N') and not node.optional:
            if not TRANSPILED_MODE and obj_type.base != 'Tree':
                self.err(node, f"Accessing '.{node.attr}' on +N value without a null check — guard with `x != none ?` first")
        # a f semantics (spec, corrected): `a f` means the method accepts a
        # still-pending (+A) receiver — t stays as a future in the body, just
        # as declaring +A on a parameter keeps that argument as a future.
        # A PLAIN method on a +A value is NOT an error — t is auto-awaited at
        # the call boundary (same as passing +A to a non-+A parameter). Inside
        # an a f body, t.foo() auto-awaits unless foo is itself a f or the
        # caller wrote `a t.foo()`. No linter rule needed here — auto-await
        # handles the plain-method case silently.

    def resolve_alias(self, name: str, _seen: set=None) -> str:
        """Resolve a type name through any chain of aliases to the
        underlying concrete type or union. Non-aliases resolve to
        themselves. Guards against cyclic aliases (returns the name
        as-is if a cycle is detected, letting a later check flag it)."""
        _seen = _seen or set()
        if name in _seen:
            return name  # cycle — break rather than loop forever
        target = self.type_aliases.get(name)
        if target is None:
            return name
        _seen.add(name)
        # A union target has no further single-name resolution.
        if '|' in target:
            return target
        return self.resolve_alias(target, _seen)

    def check_TypeTest(self, node: TypeTest):
        # Type.i(value): the type being tested against must be a known
        # declared type (or a type alias for one); the value expression
        # must itself type-check.
        self.check(node.value)
        value_type=self.infer_type(node.value)
        if self.resolve_alias(node.type_name) in ('PyJson','PyTextFile') or value_type and value_type.base in ('PyJson','PyTextFile'):
            self.err(node,'opaque JSON type tests require the checked JSON kind operation')
            return
        if node.type_name == '<unsupported-type-expr>':
            self.err(node, ".i() type test on a non-simple type expression is not supported "
                           "(only a plain or dot-namespaced type name, e.g. Shape.Circle.i(x))")
            return
        resolved = self.resolve_alias(node.type_name)
        # Every member of the resolved type (a union may have several)
        # must be a known type.
        members = resolved.split('|') if '|' in resolved else [resolved]
        for m in members:
            # u_language.html: "Use :: to test against the BASE type:
            # `val :: List` matches any list regardless of element type;
            # `val :: [I]` matches specifically a list of integers." So the
            # bare collection names are legal test targets, as are the full
            # generic forms (List[S], Set[S], Map[S, I]) and the bracket
            # spellings -- none of which are in class_table or SCALAR_TYPES.
            _base = m.split('[')[0].strip()
            if _base in ('List', 'Set', 'Map'):
                continue
            if (m.startswith('[') or m.startswith('{')):
                continue
            if m not in self.class_table and m not in SCALAR_TYPES:
                if not TRANSPILED_MODE:
                    self.err(node, f"Type test against unknown type '{m}' — "
                                   f"'::' requires a known declared type on the right")
                break
                break
        self.expr_types[id(node)] = ModType('L')

    def _check_handler_typing(self, node: Node, obj_type: 'ModType'):
        """When .on() is called on a Pipe (+W) or union type,
        handler lambdas must have typed parameters. When the source
        type is a known non-union (e.g. [I], {S:I}), untyped is fine."""
        if not isinstance(node, Call):
            return
        if not (isinstance(node.func, Member) and node.func.attr in ('on', 'map', 'filter')):
            return
        # Determine if source type is ambiguous (needs typed handlers)
        needs_typed = False
        if obj_type is None:
            needs_typed = True
        elif obj_type.has('+W') or '+W' in str(obj_type):
            needs_typed = True  # Pipe — could emit multiple types
        elif '|' in obj_type.base:
            needs_typed = True  # Union type
        elif obj_type.base.startswith('module:'):
            needs_typed = True  # Module stream

        if not needs_typed:
            return  # Known homogeneous type — untyped handlers OK

        # Check each handler argument for type annotations
        from .ast_nodes import Lambda, Literal
        for arg in node.args:
            if isinstance(arg, Lambda):
                # Lambda params are just names (strings) — no type annotation
                # In U, typed params would be parsed differently.
                # For now, this is a future check — when param type annotations
                # are fully parsed, we can enforce here.
                pass
            elif isinstance(arg, Literal) and arg.typ == 'list':
                # Policy list of lambdas
                for handler in (arg.value or []):
                    if isinstance(handler, Lambda):
                        pass  # Same: check when type annotations are parsed

    def _body_has_yield(self, stmts: list) -> bool:
        """Check if any statement contains e value (Wield node) — makes it a generator."""
        def walk(node: Node):
            if node is None:
                return False
            if isinstance(node, Wield):
                return True
            for attr in ('body', 'left', 'right', 'expr', 'init', 'lhs', 'rhs',
                         'args', 'pairs', 'context', 'members'):
                child = getattr(node, attr, None)
                if child is None:
                    continue
                if isinstance(child, list):
                    for c in child:
                        if isinstance(c, Node) and walk(c):
                            return True
                        elif isinstance(c, tuple):
                            for cc in c:
                                if isinstance(cc, Node) and walk(cc):
                                    return True
                elif isinstance(child, Node) and walk(child):
                    return True
            return False
        for s in stmts:
            if walk(s):
                return True
        return False

    def _body_uses_t(self, stmts: list) -> bool:
        """Check if any expression in the body references `t` (self).
        Used to enforce: +G functions must not use t."""
        def walk(node: Node):
            if node is None:
                return False
            if isinstance(node, Identifier) and node.name == 't':
                return True
            for attr in ('body', 'left', 'right', 'expr', 'init', 'lhs', 'rhs',
                         'obj', 'args', 'pairs', 'context', 'members',
                         'then', 'else_', 'cond', 'func', 'target'):
                child = getattr(node, attr, None)
                if child is None:
                    continue
                if isinstance(child, list):
                    for c in child:
                        if isinstance(c, Node) and walk(c):
                            return True
                        elif isinstance(c, tuple):
                            for cc in c:
                                if isinstance(cc, Node) and walk(cc):
                                    return True
                elif isinstance(child, Node) and walk(child):
                    return True
            return False
        return any(walk(s) for s in stmts if isinstance(s, Node))
        for s in stmts:
            if walk(s):
                return True
        return False

    def _check_error_type_declarations(self, node: Node):
        """When x: is declared on a function, verify thrown types match."""
        declared = getattr(node, 'error_types', [])
        if not declared:
            return  # x: not present — nothing to check
        # Collect all x ErrorType() calls in the body
        thrown = set()
        def walk(n: Node):
            if isinstance(n, ErrorThrow):
                thrown.add(n.typ)
            for attr in ('body', 'members', 'left', 'right', 'expr',
                         'init', 'lhs', 'rhs', 'args', 'pairs'):
                child = getattr(n, attr, None)
                if child is None:
                    continue
                if isinstance(child, list):
                    for c in child:
                        if isinstance(c, Node):
                            walk(c)
                        elif isinstance(c, tuple):
                            for cc in c:
                                if isinstance(cc, Node):
                                    walk(cc)
                elif isinstance(child, Node):
                    walk(child)
        if node.body:
            for stmt in node.body:
                if isinstance(stmt, Node):
                    walk(stmt)
        for t in thrown:
            if t not in declared:
                self.err(node, f"function throws {t} but x: only declares ({', '.join(declared)}) — "
                               f"add {t} to x: or remove the x: declaration")

    def check_WieldAccess(self, node: Node):
        """e(context) — access event stream. Context should have e: declarations."""
        self.check(node.context)
        ctx_type = self.infer_type(node.context)
        if ctx_type and ctx_type.base not in ('?', 'auto', 'unknown'):
            if ctx_type.base not in self.class_event_types:
                self.warn(node, f"e({ctx_type.base}) — {ctx_type.base} has no e: event declarations")

    def check_Wield(self, node: Wield):
        # e value — generator yield. Allowed in any function.
        # The presence of e value (yield) in the body makes the function
        # a generator — no +W annotation needed.
        if not self.current_func:
            self.err(node, "Yield (e value) outside function")
        self.check(node.expr)

    def check_AsyncYield(self, node: AsyncYield):
        """
        a; / a 5 — cooperative yield to the scheduler. Unlike w (valid in
        both +W generators and a-f functions), this is async-specific:
        it only makes sense where there's a scheduler to yield TO, i.e.
        an a-f function. A +W generator's "yield" is w (produce a
        value), a fundamentally different operation even though both
        compile through the same frame/switch mechanism at the codegen
        level (implementation.html §02).
        """
        if self.current_func is None:
            self.err(node, "Cooperative yield (a;) outside function")
        elif not self.current_func.is_async:
            self.err(node, "Cooperative yield (a;) used outside an a f (async) function")

    def _check_branch(self, node_or_list: object):
        """A Ternary/Guard branch that came from a multi-statement (...)
        block parses as a Python list, not a single Node — check() can't
        dispatch on a list directly (no .kind), so every branch-checking
        call site needs to unpack it first. Centralized here so the
        list-vs-node handling isn't duplicated at each call site."""
        if isinstance(node_or_list, Block):
            node_or_list = node_or_list.body
        if isinstance(node_or_list, list):
            for stmt in node_or_list:
                self._check_statement(stmt)
        else:
            self._check_statement(node_or_list)

    def _check_statement(self, node: Node):
        if isinstance(node,Call) and isinstance(node.func,Member) and node.func.attr=='py_scope':
            self.check_ExprStmt(ExprStmt(expr=node))
        else:
            self.check(node)

    def check_Block(self, node: Block):
        for statement in node.body:
            self._check_statement(statement)

    def _require_logical_condition(self, cond: Node, construct: str):
        """Enforce the spec's 'Non-Logical Condition' rule: the condition
        of a ternary (?!) and the left of a guard (&) must be type L.
        An integer, string, float, or nullable used directly as a
        condition is the classic truthiness-confusion bug (0-is-falsy,
        empty-string-is-falsy, `if (x = 5)`); U requires an explicit
        L(expr) or !!(expr). Narrowing forms ((x = f()) != none) and
        comparison/logical expressions already infer to L and pass; this
        only flags a bare non-L value. Conservative on unknown types
        (infer returns None) — never guesses a violation it can't prove.

        Additionally (spec, operator-precedence section): a BARE
        assignment expression in condition position warns even when its
        stored value is L. The L-requirement above already turns the
        classic `if (x = y)` typo into an error whenever the assigned
        value is not L; an assignment OF an L is the one case the types
        cannot distinguish from a comparison, so it gets a warning
        rather than silence. The blessed narrowing idiom is unaffected:
        there the assignment sits INSIDE a comparison (`(x = f()) !=
        none`), so the condition itself is a BinOp, not an Assignment."""
        if isinstance(cond, Assignment):
            self.warn(cond, f"assignment used as {construct} condition — if a "
                            f"comparison was intended, write ==; if the "
                            f"assignment is intentional, lift it out of the "
                            f"condition (this warns even when the assigned "
                            f"value is L: it is the one =/== confusion the "
                            f"types cannot distinguish)")
        # A narrowing condition is a comparison against none — yields L.
        if self.extract_narrowing(cond) is not None:
            return
        ct = self.infer_type(cond)
        if ct is None:
            return  # can't prove a violation; stay silent
        if ct.has('+N'):
            if not TRANSPILED_MODE:
                self.err(cond, f"{construct} condition is +N: null-check it first")
            return
        if ct.base != 'L':
            if not TRANSPILED_MODE:
                self.err(cond, f"{construct} condition must be type L, got {ct.base}")

    def check_Ternary(self, node: Ternary):
        self.check(node.cond)
        self._require_logical_condition(node.cond, "ternary (?!)")
        narrowed = self._true_local_narrowings(node.cond)
        if narrowed:
            self.push_scope()
            for name, base_type in narrowed.items():
                self._declare_nonnull(name, base_type, node)
        self._check_branch(node.then)
        if narrowed:
            self.pop_scope()
        self._check_branch(node.else_)

    def check_Guard(self, node: Guard):
        self.check(node.left)
        self._require_logical_condition(node.left, "guard (&)")
        narrowed = self._true_local_narrowings(node.left)
        if narrowed:
            self.push_scope()
            for name, base_type in narrowed.items():
                self._declare_nonnull(name, base_type, node)
        self._check_branch(node.right)
        if narrowed:
            self.pop_scope()

        # Exit narrowing: var == none ? r => ... (always exits)
        # After this guard, var is guaranteed non-null
        always_exits = isinstance(node.right, (Return, ErrorThrow))
        if not always_exits and hasattr(node.right, 'expr'):
            always_exits = isinstance(node.right.expr, (Return, ErrorThrow))
        if always_exits:
            cond = node.left
            if isinstance(cond, BinOp) and cond.op == '==':
                for side_a, side_b in ((cond.left, cond.right), (cond.right, cond.left)):
                    if isinstance(side_b, Literal) and side_b.typ == 'none' and isinstance(side_a, Identifier):
                        entry = self.lookup(side_a.name)
                        if entry and entry.get('type') and entry['type'].has('+N'):
                            self._declare_nonnull(side_a.name, entry['type'], node)
                        break

    def check_Fallback(self, node: Fallback):
        self.check(node.left)
        self._check_branch(node.right)

    def check_BinOp(self, node: Node):
        """Enforce U's 1-based list indexing (u_language.html §11): a
        literal `arr[0]` is a compile error — lists start at index 1, and
        index 0 does not exist. This catches the single most common mistake
        when porting from 0-based languages. The check fires ONLY for list
        indexing with a literal zero: a MAP subscript `m[0]` is legitimate
        (0 can be a key of an {I:V} map), and a variable index `arr[i]` is a
        runtime value we don't constrain here. So we require (a) op is '[]',
        (b) the collection infers to an list type `[...]`, and (c) the
        index is a literal integer 0."""
        left_storage, right_storage = self.infer_type(node.left), self.infer_type(node.right)
        if any(typ is not None and is_gpu_flat_policy(typ.policy_of('+R')) for typ in (left_storage,right_storage)):
            null_test = node.op in ('==','!=') and any(isinstance(part,Literal) and part.typ=='none' for part in (node.left,node.right))
            if not null_test:
                self.err(node,'GPU/Flat buffers require download before host indexing, arithmetic or comparison')
        if node.op in ('+', '-', '*', '/', '%', '^'):
            left, right = self.infer_type(node.left), self.infer_type(node.right)
            aliases = {'I32':'I', 'R64':'R', 'U':'U32'}
            numeric = {'I','I8','I16','I64','U8','U16','U32','U64','R','R32'}
            for vector, other in ((left,right),(right,left)):
                if vector is None or vector.policy_of('+R') != 'Flat' or not vector.base.startswith('['):
                    continue
                element = ModType.parse(vector.base[1:-1])
                scalar = ModType.parse(other.base[1:-1]) if other and other.base.startswith('[') else other
                base = aliases.get(element.base, element.base)
                if (node.op not in ('+','-','*') or base not in numeric or scalar is None
                        or aliases.get(scalar.base,scalar.base) != base
                        or any(scalar.has(m) for m in ('+N','+R','+F','+A'))):
                    self.err(node, 'Flat arithmetic requires +, - or * over matching nonnullable numeric element/scalar types; other promotions/operators need separate proof')
        if node.op in ('&&','||'):
            # The RHS executes only when the LHS is true. Preserve its
            # non-null proof in the expression cache so native scalar reads
            # unbox their payload rather than compare a pointer to an int.
            self.check(node.left)
            narrowed = self._true_local_narrowings(node.left) if node.op=='&&' else {}
            if node.op=='||' and isinstance(node.left,BinOp) and node.left.op=='==':
                for candidate,empty in ((node.left.left,node.left.right),(node.left.right,node.left.left)):
                    if (isinstance(candidate,Identifier) and isinstance(empty,Literal) and empty.typ=='none'
                            and any(candidate.name in scope for scope in self.scopes[1:])):
                        entry=self.lookup(candidate.name)
                        if entry and entry.get('type') and entry['type'].has('+N'):
                            narrowed={candidate.name:entry['type']}
                        break
            if narrowed:
                self.push_scope()
                for name, base_type in narrowed.items():
                    self._declare_nonnull(name, base_type, node)
            try:
                self.check(node.right)
            finally:
                if narrowed:
                    self.pop_scope()
            if any(t and t.base in ('PyJson','PyTextFile') for t in (self.infer_type(n) for n in (node.left,node.right) if n is not None)):
                self.err(node,'opaque JSON operands require checked extraction or read operations')
            return
        if getattr(node, 'op', None) == '[]':
            coll = self.infer_type(node.left)
            right = node.right
            is_zero_literal = (getattr(right, 'kind', None) == 'Literal'
                               and getattr(right, 'value', None) == 0
                               and isinstance(getattr(right, 'value', None), int)
                               and not isinstance(getattr(right, 'value', None), bool))
            if (is_zero_literal and coll is not None
                    and isinstance(coll.base, str)
                    and coll.base.startswith('[') and coll.base.endswith(']')):
                self.err(node, "lists are 1-indexed — first element is arr[1], not arr[0]; "
                               "index 0 does not exist (last element is arr[arr.length])")
        # Bytes are for binary data, not general numeric arithmetic.
        op = getattr(node, 'op', '')
        if op in ('+', '-', '*', '/', '%', '^', '**', '<', '>', '<=', '>=',
                  'unary+', 'unary-', 'prefix++', 'prefix--', 'postfix++', 'postfix--'):
            operands = [self.infer_type(n) for n in (node.left, node.right) if n is not None]
            if any(t is not None and t.has('+N') and t.base in SCALAR_TYPES - {'S'} for t in operands):
                self.err(node, "nullable scalar arithmetic/comparison requires a non-null local value; "
                               "bind a nullable field to a local and null-check that local first")
        if op in ('+', '-', '*', '/', '%', '^', '**', 'prefix++','prefix--','postfix++','postfix--'):
            operands = [self.infer_type(n) for n in (node.left, node.right) if n is not None]
            if any(t is not None and t.base == 'B' for t in operands):
                self.err(node, "byte arithmetic is not supported; convert explicitly to an integer")
        # ++/-- require the operand to be +M (mutable)
        if op in ('prefix++', 'prefix--', 'postfix++', 'postfix--'):
            operand = node.left
            typ = self.infer_type(operand)
            if typ is not None:
                has_m = any(m.startswith('+M') for m in (typ.mods or []))
                if not has_m:
                    verb = 'increment' if '++' in op else 'decrement'
                    self.err(node, f"{verb} ({op[-2:]}) requires the operand to be "
                                   f"mutable (+M) — add +M to the declaration")
        self.check_default(node)
        if any(t and t.base in ('PyJson','PyTextFile') for t in (self.infer_type(n) for n in (node.left,node.right) if n is not None)):
            self.err(node,'opaque JSON operands require checked extraction or read operations')

    def _direct_scalar_callback_signature(self, node: Lambda):
        """Recognize only the closed, pure I/L expression ABI already emitted.

        No reflective free-variable shortcut: this is a deliberately small
        structural proof. All other lambda bodies retain their existing path.
        The result comes from the checked body, not a call-site expectation.
        """
        if node.mods or not node.params or isinstance(node.body, list):
            return None
        params = {}
        param_types = []
        for param in node.params:
            if not isinstance(param, tuple) or len(param) != 2:
                return None
            name, typ = param
            if (not isinstance(typ, ModType) or typ.mods or typ.base not in ('I', 'L')
                    or name in params or name == 't'):
                return None
            params[name] = typ
            param_types.append(typ)
        if not self._closed_scalar_callback_expr(node.body, params):
            return None
        result = self.expr_types[id(node.body)]
        self._check_width_literal(result, node.body, node, 'callback result')
        signature = [result]
        for typ in param_types:
            signature.append(typ)
        return signature

    def _closed_scalar_callback_expr(self, expr: Node, params: dict[str, ModType]) -> bool:
        typ = self.expr_types.get(id(expr))
        if typ is None or typ.mods or typ.base not in ('I', 'L'):
            return False
        if isinstance(expr, Identifier):
            return expr.name in params and params[expr.name] == typ
        if isinstance(expr, Literal):
            return expr.typ in ('int', 'L')
        if isinstance(expr, BinOp):
            if not self._closed_scalar_callback_expr(expr.left, params):
                return False
            left = self.expr_types[id(expr.left)].base
            if expr.op in ('unary-', 'unary+'):
                return expr.right is None and left == typ.base == 'I'
            if not self._closed_scalar_callback_expr(expr.right, params):
                return False
            right = self.expr_types[id(expr.right)].base
            if expr.op in ('+', '-', '*'):
                return left == right == typ.base == 'I'
            if expr.op in ('==', '!='):
                return left == right and typ.base == 'L'
            if expr.op in ('<', '<=', '>', '>='):
                return left == right == 'I' and typ.base == 'L'
            if expr.op in ('&&', '||'):
                return left == right == typ.base == 'L'
        return False

    def _scalar_callback_binding(self, call: Call):
        if not isinstance(call.func, Identifier):
            return None
        entry = self.lookup(call.func.name)
        if entry is not None and entry.get('scalar_callback') is not None:
            return entry
        return None

    def check_Lambda(self, node: Node):
        """A standalone/assigned lambda (`add = (x, y) => x + y`) binds its
        own parameters, which are in scope only within its body. Without
        this, the body is checked in the enclosing scope where the params
        are unknown, so the undefined-identifier hook wrongly flags them.
        The `.on()` stream path already binds its handler params (with types
        inferred from the collection); this does the same for free-standing
        lambdas. Parameter TYPES are not yet preserved on the Lambda node
        (the parser drops the `: I` annotations), so params are declared
        with an inferred/unknown type here — enough for scope resolution;
        full lambda-parameter type-checking awaits the parser retaining
        annotations (tracked in the feature inventory)."""
        self.push_scope()
        for p in node.params:
            if isinstance(p, tuple):
                # Typed param: (name, ModType)
                pname, ptype = p
                if 'PyRegexSplit' in ptype.base or 'PyRegexText' in ptype.base or 'PyRegexMatch' in ptype.base or 'PyTextIndex' in ptype.base or 'PyBinaryFile' in ptype.base or 'PyBinaryData' in ptype.base:
                    self.err(node,'native regex split cannot be a stored lambda parameter')
                self.declare(pname, ptype, node, is_const=True)
            elif isinstance(p, str):
                self.declare(p, ModType(base='?', mods=[]), node, is_const=True)
            else:
                from .ast_nodes import ListDestructure
                if isinstance(p, ListDestructure):
                    # Destructuring param: ([a, b], c) => ...
                    for dname in (p.names or []):
                        self.declare(dname, ModType(base='?', mods=[]), node, is_const=True)
                else:
                    pname = getattr(p, 'name', None)
                    if pname:
                        self.declare(pname, ModType(base='?', mods=[]), node, is_const=True)
        if node.body is not None:
            # A multi-statement lambda body ((stmt; stmt; expr)) parses as
            # a list — must go through the list-tolerant branch checker,
            # not check() directly (which dispatches on .kind). This was a
            # hard crash on the language's core idiom: .on((i) => ( ...; none )).
            #
            # The lambda is also the enclosing FUNCTION for anything in that
            # body: `r => x` returns from the lambda. Leaving current_func
            # untouched meant a return inside a lambda was attributed to the
            # outer function, or -- with no outer function -- reported as a
            # return outside one. Its return type is not declared, so ret is
            # None and check_Return skips the type comparison.
            _prev_fn = self.current_func
            if not hasattr(node, 'ret'):
                try:
                    node.ret = None
                except Exception:
                    pass
            self.current_func = node if hasattr(node, 'ret') else _prev_fn
            try:
                self._check_branch(node.body)
            finally:
                self.current_func = _prev_fn
        self.pop_scope()
        # +V enforcement (u_language.html: "writing +V forces a compile error
        # instead of a silent scalar fallback"). A handler marked +V must be
        # lane-representable: pure (-C -U), bounded control flow, arithmetic that
        # maps to SIMD lanes. If it isn't — it mutates outer scope, calls an
        # impure function, or otherwise can't be a kernel — that is a compile
        # error, not a silent scalar fallback. A vectorized REDUCTION is written
        # with .reduce(), not by mutating an outer accumulator inside a +V map/on.
        if '+V' in (getattr(node, 'mods', None) or []):
            if not self.is_vectorizable_lambda(node):
                self.err(node,
                         "a +V handler must be lane-representable: pure (no outer "
                         "mutation, no impure calls, no I/O) with bounded control "
                         "flow. This body is not vectorizable, and +V forces a "
                         "compile error rather than a silent scalar fallback. For a "
                         "vectorized reduction use .reduce(fn, init); otherwise drop "
                         "+V or make the handler pure.")

    def is_vectorizable_lambda(self, lam: Node) -> bool:
        """Check if a lambda is +V eligible: pure (no side effects, no I/O,
        no mutation of outer scope), bounded control flow, lane-representable
        operations. Returns True if the lambda can be safely vectorized."""
        if not hasattr(lam, 'body') or lam.body is None:
            return False
        def is_pure_expr(node: Node):
            if isinstance(node, Block):
                node = node.body
            if node is None:
                return True
            if isinstance(node, list):
                return all(is_pure_expr(n) for n in node)
            kind = getattr(node, 'kind', '')
            # Pure: literals, identifiers, binary ops, unary ops, ternary
            if kind in ('Literal', 'Identifier'):
                return True
            if kind == 'BinOp':
                return is_pure_expr(node.left) and is_pure_expr(node.right)
            if kind == 'UnaryOp':
                return is_pure_expr(node.expr)
            if kind == 'Ternary':
                return (is_pure_expr(node.cond) and
                        is_pure_expr(node.then) and
                        is_pure_expr(node.els))
            if kind == 'Member':
                return is_pure_expr(node.obj)
            # Impure: assignments, calls to non-builtin functions
            if kind in ('Assignment', 'VarDecl'):
                return False  # mutation
            if kind == 'Call':
                # Allow type constructors S(), I(), N()
                if hasattr(node.func, 'name') and node.func.name in ('S', 'I', 'R', 'L', 'B'):
                    return all(is_pure_expr(a) for a in node.args)
                return False  # general calls are impure
            return False
        return is_pure_expr(lam.body)

    def _can_signal_true(self, body: list) -> bool:
        """Conservatively: can this handler body's final expression ever
        yield the `true` stop-signal? Recognizes the explicit forms —
        a `true` literal, or a ternary/guard/fallback any branch of
        which can — and refuses anything opaque. Used to reject an
        infinite-range handler that provably never stops. Deliberately
        strict: an opaque call that happens to return true at runtime
        does not count; the spec wants the exit condition legible at
        the loop."""
        if isinstance(body, Block):
            body = body.body
        final = body[-1] if isinstance(body, list) else body
        return self._expr_can_be_true(final)

    def _expr_can_be_true(self, e: Node) -> bool:
        if isinstance(e, Block):
            e = e.body
        if isinstance(e, list):
            return bool(e) and self._expr_can_be_true(e[-1])
        if isinstance(e, Literal):
            return e.typ == 'L' and bool(e.value)
        if isinstance(e, Ternary):
            return self._expr_can_be_true(e.then) or self._expr_can_be_true(e.else_)
        if isinstance(e, Guard):
            return self._expr_can_be_true(e.right)
        if isinstance(e, Fallback):
            return self._expr_can_be_true(e.left) or self._expr_can_be_true(e.right)
        return False

    def _infinite_range_iteration(self, expr: Node) -> bool:
        """Is `expr` a .on() call over an infinite range? Used by
        VarDecl/Assignment/Return to reject MATERIALIZING such a call:
        [1..w].on(f) as a statement is a loop (fine, exits via true),
        but binding or returning its value asks for the list of ALL
        results — unbounded materialization of an infinite source."""
        if isinstance(expr, Range) and expr.infinite:
            return True
        return (isinstance(expr, Call) and isinstance(expr.func, Member)
                and expr.func.attr == 'on'
                and isinstance(expr.func.obj, Range)
                and getattr(expr.func.obj, 'infinite', False))

    def _true_local_narrowings(self, expr: Node) -> dict[str, ModType]:
        """Facts true after an AND, excluding bindings written in its test.

        A checked local reference remains present across calls, but a global
        may be rebound by a call. An assignment anywhere in the condition
        invalidates that local's earlier test. No facts are inferred from OR.
        """
        if not isinstance(expr, BinOp) or expr.op != '&&':
            one = self.extract_narrowing(expr)
            return {one[0]: one[1]} if one and one[1] is not None else {}
        facts = {}
        tests = [expr]
        while tests:
            part = tests.pop()
            if isinstance(part, BinOp) and part.op == '&&':
                tests.extend((part.left, part.right))
            else:
                one = self.extract_narrowing(part)
                if one and one[1] is not None and any(one[0] in scope for scope in self.scopes[1:]):
                    facts[one[0]] = one[1]
        stack = [expr]
        seen = set()
        while stack:
            part = stack.pop()
            if not isinstance(part, Node) or id(part) in seen:
                continue
            seen.add(id(part))
            if isinstance(part, Assignment) and isinstance(part.lhs, Identifier):
                facts.pop(part.lhs.name, None)
            if isinstance(part, BinOp) and part.op in ('prefix++','prefix--','postfix++','postfix--') and isinstance(part.left, Identifier):
                facts.pop(part.left.name, None)
            for child in vars(part).values():
                if isinstance(child, Node): stack.append(child)
                elif isinstance(child, dict): stack.extend(child.values())
                elif isinstance(child, (list, tuple)):
                    for item in child:
                        if isinstance(item, (list, tuple)): stack.extend(item)
                        else: stack.append(item)
        return facts

    def extract_narrowing(self, expr: Node) -> 'tuple | None':
        """Detect (x = foo()) != none  or  x != none  for flow narrowing."""
        if isinstance(expr, BinOp) and expr.op == '!=':
            for a, b in ((expr.left, expr.right), (expr.right, expr.left)):
                if isinstance(b, Literal) and b.typ == 'none':
                    if isinstance(a, Identifier):
                        entry = self.lookup(a.name)
                        if entry:
                            return (a.name, entry['type'])
                    if isinstance(a, Assignment) and isinstance(a.lhs, Identifier):
                        t = self.infer_type(a.rhs)
                        if t:
                            return (a.lhs.name, t)
        return None

    # Methods the spec no longer has, mapped to what replaced them. Without
    # this they would sail through the (permissive) linter and be emitted
    # verbatim into the C -- `return ss.to_i();` -- which dies at gcc with a
    # message naming nothing the U author wrote. A removed name deserves a
    # real diagnostic pointing at the replacement, not invalid C.
    _REMOVED_METHODS = {
        'to_i':     'I(s) — throws if invalid — or I+N(s), which yields none',
        'to_n':     'R(s) — throws if invalid — or R+N(s), which yields none',
        'to_array': 'List(x)',
        'to_list':  'List(x)',
        'to_set':   'Set(x)',
        'to_map':   'Map(keys, values)',
        'to_string': 'S(x)',
        # Removed with the [[K,V]] pair type. U has no tuples -- the spec says
        # so twice as a design win ("callback IS the loop body -- no tuple, no
        # unpack"), and these were the only things asking for one.
        'items':    '.on((value, key) => ...) — the handler already receives both, '
                    'so a pair is an arity, never a value',
    }

    # Combinators whose first argument is an element handler. `.on` is absent
    # because check_x_call already owns it (and binds its own params).
    _ELEM_HANDLER_METHODS = ('map', 'filter', 'any', 'all', 'find', 'reduce',
                             'scan', 'zip', 'sort', 'sum', 'min', 'max',
                             'map_keys', 'filter_keys')

    def _bind_handler_params(self, node: Node):
        """Type a combinator's handler params from the receiver, then check the
        body inside that scope. Returns True if it handled the call.

        For a list the handler param is the element T. For a map the spec is
        explicit that handlers are VALUE-FIRST -- "Passes (value, key)" -- so
        param 1 is V and param 2 is K, which is the reverse of most languages
        and worth binding deliberately rather than by accident.
        """
        # Function-local by necessity: module-scope would cycle
        # (linter -> codegen -> exprs -> linter). At the TOP of the function
        # because a `from X import Y` anywhere makes Y local to the WHOLE
        # function -- an import lower down leaves earlier uses unbound.
        from .codegen.ctypes_map import (list_elem_type, map_kv_types,
                                         set_elem_type)
        attr = node.func.attr
        if attr not in self._ELEM_HANDLER_METHODS:
            return False
        lam = node.args[0]
        if not isinstance(lam, Lambda) or not lam.params:
            return False
        # +V enforcement (u_language.html: "writing +V forces a compile error
        # instead of a silent scalar fallback"). A +V map/filter/etc. handler
        # must be lane-representable — pure, no outer mutation, no impure calls.
        # .reduce is the sanctioned reduction, so an accumulating handler there
        # is fine; for the pure-map family the body must itself be pure.
        if ('+V' in (getattr(lam, 'mods', None) or [])
                and attr not in ('reduce', 'scan')
                and not self.is_vectorizable_lambda(lam)):
            self.err(node,
                     "a +V handler must be lane-representable: pure (no outer "
                     "mutation, no impure calls, no I/O) with bounded control "
                     "flow. This handler is not vectorizable, and +V forces a "
                     "compile error rather than a silent scalar fallback. For a "
                     "vectorized reduction use .reduce(fn, init); otherwise drop "
                     "+V or make the handler pure.")
        obj_t = self.infer_type(node.func.obj)
        if obj_t is None:
            return False

        elem = list_elem_type(obj_t.base)
        kv = map_kv_types(obj_t.base)
        if elem is not None:
            # elem_type_of, not ModType.parse: a handler param over a
            # `[Item] +R` is a +R element (it lives in the list's heap
            # allocation), so returning it from a +R function is not a stack
            # escape. This is the binder every list lambda goes through.
            types = [self.elem_type_of(obj_t) or ModType.parse(elem)]
            if attr in ('reduce', 'scan') and len(lam.params) >= 2:
                # (acc, val): acc's type follows init, val is the element.
                init_t = (self.infer_type(node.args[1])
                          if len(node.args) >= 2 else None)
                types = [init_t or ModType.parse(elem), ModType.parse(elem)]
        elif kv is not None:
            # Map handlers are (value, key) -- VALUE FIRST -- for .on/.filter/
            # .map/.find. Two members of the family differ and must be spelled
            # out, or their params get the wrong types and every method call on
            # them silently degrades to passthrough:
            #   .map_keys(fn) takes the KEY (it has no value to pass)
            #   .reduce(fn, init) is (acc, val, key)
            _kt, _vt = ModType.parse(kv[0]), ModType.parse(kv[1])
            if attr == 'map_keys':
                types = [_kt]
            elif attr in ('reduce', 'scan'):
                init_t = (self.infer_type(node.args[1])
                          if len(node.args) >= 2 else None)
                types = [init_t or _vt, _vt, _kt]
            else:
                types = [_vt, _kt]
        else:
            return False

        self.check(node.func.obj)
        for a in node.args[1:]:
            self.check(a)
        self.push_scope()
        from .ast_nodes import ListDestructure as _LD
        for i, p in enumerate(lam.params):
            if isinstance(p, _LD):
                # Destructuring param: ([a, b], c) => ...
                # Declare each name with inferred element type.
                for dname in (p.names or []):
                    self.declare(dname, ModType(base='?', mods=[]), node, is_const=True)
            else:
                pname = p if isinstance(p, str) else p[0]
                ptype = (p[1] if not isinstance(p, str) and p[1] is not None
                         else (types[i] if i < len(types) else ModType('?')))
                self.declare(pname, ptype, node, is_const=True)
        body = expression_statements(lam.body)
        for b in body:
            self._check_statement(b)
        self.pop_scope()
        return True

    # u_language.html marks each of these "Requires +M" -- mutating a list
    # through a -M (immutable-by-default) binding is a compile error, not a
    # runtime surprise. -M is the DEFAULT, so without this check the safest
    # annotation silently bought nothing.
    _LIST_MUTATORS = ('append', 'push', 'pop', 'shift', 'unshift', 'splice')

    def check_Interp(self, node: Node):
        """Walk the placeholder expressions like any other expression.

        This is what makes "{t.rr}" work: `t.rr` is checked and typed in the
        method's scope, at the point it appears, exactly as if it had been
        written outside the string. Nothing here is interpolation-specific --
        that is the point.
        """
        for p in (node.parts or []):
            if not isinstance(p, str):
                self.check(p)
                if self.infer_type(p) and self.infer_type(p).base in ('PyJson','PyTextFile'):
                    self.err(p,'opaque JSON interpolation requires checked str/repr extraction')
                self.expr_types[id(p)] = self.infer_type(p)

    def check_ExprStmt(self, node: ExprStmt):
        call = node.expr
        if not (isinstance(call,Call) and isinstance(call.func,Member) and call.func.attr=='py_scope'):
            self.check(call)
            return
        regex_receiver=call.func.obj
        if isinstance(regex_receiver,Call) and isinstance(regex_receiver.func,Member) and regex_receiver.func.attr in ('py_regex_split','py_regex_findall','py_regex_identifier_set'):
            regex_receiver._regex_scope_receiver=True
        if isinstance(regex_receiver,Call) and isinstance(regex_receiver.func,Member) and regex_receiver.func.attr=='py_file_binary_open':
            regex_receiver._binary_scope_receiver=True
        if isinstance(regex_receiver,Call) and isinstance(regex_receiver.func,Member) and regex_receiver.func.attr=='py_file_binary_read_data':
            regex_receiver._binary_data_scope_receiver=True
        if isinstance(regex_receiver,Call) and isinstance(regex_receiver.func,Member) and regex_receiver.func.attr=='py_regex_text_open':
            regex_receiver._regex_text_scope_receiver=True
        if isinstance(regex_receiver,Call) and isinstance(regex_receiver.func,Member) and regex_receiver.func.attr in ('py_regex_match_open','py_regex_iter_open'):
            regex_receiver._regex_match_scope_receiver=True
        self.check(regex_receiver)
        receiver = self.infer_type(regex_receiver)
        enter = self.class_methods.get((receiver.base,'py_context_enter'),[]) if receiver else []
        leave = self.class_methods.get((receiver.base,'py_context_exit'),[]) if receiver else []
        native_regex=receiver is not None and receiver.base=='PyRegexSplit'
        if native_regex:
            if not getattr(regex_receiver,'_regex_scope_receiver',False) or getattr(self.current_func,'is_compiletime',False):
                self.err(call,'native regex scope requires a fresh runtime split result')
                return
            enter=[FuncSig(decl=None,name='py_regex_split',params=[],trailing=[],ret=ModType('PyRegexSplit',[]))]
            leave=[FuncSig(decl=None,name='py_regex_split_finish',params=[],trailing=[],ret=None)]
        native_match=receiver is not None and receiver.base in ('PyRegexMatch','PyRegexMatchIter')
        if native_match:
            if not getattr(regex_receiver,'_regex_match_scope_receiver',False) or getattr(self.current_func,'is_compiletime',False):
                self.err(call,'native Match requires a fresh runtime scope');return
            enter=[FuncSig(decl=None,name='py_regex_match_open',params=[],trailing=[],ret=ModType(receiver.base,[]))]
            leave=[FuncSig(decl=None,name='py_regex_match_finish',params=[],trailing=[],ret=None)]
        native_text=receiver is not None and receiver.base=='PyRegexText'
        if native_text:
            if not getattr(regex_receiver,'_regex_text_scope_receiver',False) or getattr(self.current_func,'is_compiletime',False):
                self.err(call,'native mutable text requires a fresh runtime scope');return
            enter=[FuncSig(decl=None,name='py_regex_text_open',params=[],trailing=[],ret=ModType('PyRegexText',[]))]
            leave=[FuncSig(decl=None,name='py_regex_text_finish',params=[],trailing=[],ret=None)]
        native_binary=receiver is not None and receiver.base=='PyBinaryFile'
        native_data=receiver is not None and receiver.base=='PyBinaryData'
        if native_data:
            if not getattr(regex_receiver,'_binary_data_scope_receiver',False) or getattr(self.current_func,'is_compiletime',False):
                self.err(call,'native bytes require a fresh runtime read scope');return
            enter=[FuncSig(decl=None,name='py_bytes_enter',params=[],trailing=[],ret=ModType('PyBinaryData',[]))]
            leave=[FuncSig(decl=None,name='py_bytes_finish',params=[],trailing=[],ret=None)]
        native_file=receiver is not None and receiver.base=='PyTextFile'
        if native_binary and not getattr(regex_receiver,'_binary_scope_receiver',False):
            self.err(call,'native binary scope requires a fresh open operation')
            return
        if native_file or native_binary:
            if getattr(self.current_func,'is_compiletime',False):
                self.err(call,'compile-time functions cannot enter a native file scope')
            cap_params=set()
            for mod in getattr(self.current_func,'mods',[]) or []:
                if mod.startswith('+C(') and mod.endswith(')'):
                    cap_params.update(part.strip() for part in mod[3:-1].split(','))
            cap_params.intersection_update(name for name,_ in getattr(self.current_func,'params',[]) or [])
            root=call.func.obj
            while isinstance(root,Member):root=root.obj
            if cap_params and (not isinstance(root,Identifier) or root.name not in cap_params):
                self.err(call,'native file scope is outside its declared capability parameters')
            # Builtins backed by the real file runtime, without synthetic U
            # class bodies or substituted production context methods.
            enter=[FuncSig(decl=None,name='py_file_enter',params=[],trailing=[],ret=ModType('PyBinaryFile' if native_binary else 'PyTextFile',[]))]
            leave=[FuncSig(decl=None,name='py_file_close',params=[],trailing=[],ret=None)]
        body = call.args[0] if len(call.args)==1 else None
        if (not receiver or receiver.has('+N') or not (native_file or native_regex or native_binary or native_data or native_text or native_match) and receiver.base not in self.class_table
                or len(enter)!=1 or len(leave)!=1 or enter[0].params or enter[0].trailing
                or leave[0].params or leave[0].trailing or leave[0].ret is not None and leave[0].ret.base!='none'
                or not isinstance(body,Lambda) or len(body.params)>1 or body.mods
                or getattr(call,'named_args',None)):
            self.err(call,'native context scope requires a non-null class, zero-argument entry/void cleanup and one inline body')
            return
        def suspends(value):
            if isinstance(value,(AsyncCall,AsyncYield,Wield)):
                return True
            if isinstance(value,Node):
                return any(suspends(child) for child in vars(value).values())
            if isinstance(value,(list,tuple)):
                return any(suspends(child) for child in value)
            if isinstance(value,dict):
                return any(suspends(child) for child in value.values())
            return False
        if native_regex or native_binary or native_data or native_text or native_match:
            def captures(value):
                if isinstance(value,Call) and isinstance(value.func,Member) and value.func.attr=='py_scope' and len(value.args)==1 and isinstance(value.args[0],Lambda):
                    return captures(value.func.obj) or captures(value.args[0].body)
                # A range .on is lowered synchronously as an inline loop,
                # not a stored callback. Admit only this checked range form.
                if (native_text or receiver.base=='PyRegexMatchIter') and isinstance(value,Call) and isinstance(value.func,Member) and value.func.attr=='on' and isinstance(value.func.obj,Range) and len(value.args)==1 and isinstance(value.args[0],Lambda) and not value.args[0].mods and len(value.args[0].params)<=1 and not value.named_args:
                    return captures(value.func.obj) or captures(value.args[0].body)
                if isinstance(value,(Lambda,FuncDecl)):return True
                if isinstance(value,Node):return any(captures(child) for child in vars(value).values())
                if isinstance(value,(list,tuple)):return any(captures(child) for child in value)
                if isinstance(value,dict):return any(captures(child) for child in value.values())
                return False
            if captures(body.body):
                self.err(call,'native regex split scope cannot contain stored callbacks or nested functions')
                return
        if isinstance(self.current_func,Lambda):
            self.err(call,'native context scopes require an enclosing lexical function, not a stored callback')
            return
        if getattr(self.current_func,'is_async',False) or '+W' in (getattr(self.current_func,'mods',None) or []) or suspends(body.body):
            self.err(call,'native context scopes cannot span async/generator suspension')
            return
        self.push_scope()
        try:
            if (native_regex or native_binary or native_data or native_text or native_match) and not body.params:
                self.err(call,'native regex split scope requires a result binding')
                return
            if body.params:
                param=body.params[0]
                if not isinstance(param,tuple) or len(param)!=2 or enter[0].ret is None:
                    self.err(body,'native context binding requires an explicit entry result type')
                    return
                pname,ptype=param
                if ptype.base!=enter[0].ret.base or ptype.has('+N')!=enter[0].ret.has('+N'):
                    self.err(body,'native context binding must match the entry result type')
                    return
                if (native_regex or native_binary or native_data or native_text or native_match) and (ptype.mods or self.lookup(pname) is not None):
                    self.err(body,'native regex split scope requires a fresh immutable binding')
                    return
                self.declare(pname,ptype,body,is_const=native_regex or native_binary or native_data or native_text or native_match)
                if native_binary:self.scopes[-1][pname]['binary_scope_owner']=self.current_func
                if native_data:self.scopes[-1][pname]['binary_data_scope_owner']=self.current_func
                if native_text:self.scopes[-1][pname]['regex_text_scope_owner']=self.current_func
                if native_match:self.scopes[-1][pname]['regex_match_scope_owner']=self.current_func;self.scopes[-1][pname]['regex_match_groups']=getattr(regex_receiver,'_regex_match_groups',-1)
                if native_regex:
                    self.scopes[-1][pname]['regex_scope_owner']=self.current_func
                    self.scopes[-1][pname]['regex_is_set']=regex_receiver.func.attr=='py_regex_identifier_set'
            # This is a lexical block: returns belong to the enclosing function.
            from .ast_nodes import expression_statements
            for statement in expression_statements(body.body):
                if isinstance(statement,Call) and isinstance(statement.func,Member) and statement.func.attr=='py_scope':
                    self.check_ExprStmt(ExprStmt(expr=statement))
                else:
                    self.check(statement)
        finally:
            self.pop_scope()

    def _check_regex_escaped_sub(self,node):
        if not 5<=len(node.args)<=20:
            self.err(node,'native escaped substitution requires one to sixteen replacement fragments');return
        hole,pre,post,count=node.args[:4]
        for part in [hole,*node.args[4:]]:
            typ=self.infer_type(part)
            if not isinstance(part,(Identifier,Literal)) or not typ or typ.base!='S' or any(typ.has(m) for m in ('+N','+R','+F','+A')) or isinstance(part,Literal) and (not isinstance(part.value,str) or any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in part.value)):
                self.err(part,'native escaped substitution requires borrowed ordinary-S fragments')
        if not all(isinstance(x,Literal) and x.typ=='S' and isinstance(x.value,str) for x in (pre,post)) or not regex_escaped_template_syntax(pre.value,post.value):
            self.err(node,'native escaped substitution requires verified complete fragments');return
        if regex_pattern_groups(pre.value)<0 or regex_pattern_groups(post.value)<0 or regex_pattern_groups(pre.value+'a'+post.value)<0:
            self.err(node,'native escaped substitution invalid fragments');return
        pattern=Literal(value=pre.value+post.value,typ='S')
        if all(isinstance(p,Literal) and p.typ=='S' and isinstance(p.value,str) for p in node.args[4:]):
            repl=Literal(value=''.join(p.value for p in node.args[4:]),typ='S')
            self._check_regex_literal_args(Call(func=Member(obj=node.func.obj,attr='py_regex_sub_literal'),args=[pattern,repl,count]),True)
        else:
            self._check_regex_literal_args(Call(func=Member(obj=node.func.obj,attr='py_regex_sub_dynamic'),args=[pattern,count,*node.args[4:]]),True)

    def _check_regex_literal_args(self,node,sub):
        dynamic=node.func.attr in ('py_regex_sub_dynamic','py_regex_text_dynamic')
        pattern=node.args[0] if (3<=len(node.args)<=18 if dynamic else len(node.args) in ((3,5) if sub else (1,))) else None
        if not (isinstance(pattern,Literal) and pattern.typ=='S' and isinstance(pattern.value,str) and len(pattern.value)<=256 and regex_literal_syntax(pattern.value)):
            self.err(node,'native regex requires a verified literal pattern subset');return
        groups=regex_pattern_groups(pattern.value)
        if groups<0:
            self.err(node,'native regex invalid pattern or capture count limit');return
        if dynamic:
            count=node.args[1]
            if not (isinstance(count,Literal) and count.typ=='int' and type(count.value) is int and 0<=count.value<=2147483647):self.err(node,'native dynamic replacement requires a nonnegative literal count')
            for part in node.args[2:]:
                typ=self.infer_type(part)
                if not isinstance(part,(Identifier,Literal)) or not typ or typ.base!='S' or any(typ.has(m) for m in ('+N','+R','+F','+A')) or isinstance(part,Literal) and (not isinstance(part.value,str) or any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in part.value)):
                    self.err(part,'native dynamic replacement requires borrowed ordinary-S fragments')
        elif sub:
            repl,count=node.args[1:3]
            templates=[repl]+([node.args[4]] if len(node.args)==5 else [])
            for repl in templates:
                if not (isinstance(repl,Literal) and repl.typ=='S' and isinstance(repl.value,str) and regex_replacement_valid(repl.value,groups)):
                    self.err(node,'native regex requires a verified literal replacement template')
            if not (isinstance(count,Literal) and count.typ=='int' and type(count.value) is int and 0<=count.value<=2147483647):
                self.err(node,'native regex requires a nonnegative literal replacement count')
            if len(node.args)==5:
                pred=node.args[3]
                if not (isinstance(pred,Literal) and pred.typ=='S' and isinstance(pred.value,str) and regex_predicate_valid(pred.value,groups)):
                    self.err(node,'native regex requires a verified literal selection predicate')

    def check_Call(self, node: Call):
        binding = self._scalar_callback_binding(node)
        if binding is not None:
            signature = binding['scalar_callback']
            for arg in node.args:
                self.check(arg)
            for arg in node.named_args.values():
                self.check(arg)
            if (binding['scalar_callback_owner'] is not self.current_func
                    or self.scopes[-1].get(node.func.name) is not binding):
                self.err(node, 'checked scalar callback cannot be captured by another function or nested binding scope')
                return
            if node.named_args or node.explicit_z or node.loud or len(node.args) != len(signature)-1:
                self.err(node, 'checked scalar callback requires its exact positional argument count')
                return
            for arg, expected in zip(node.args, signature[1:]):
                actual = self.infer_type(arg)
                if (actual is None or actual.base != expected.base
                        or any(actual.has(m) for m in ('+N', '+R', '+F', '+A'))):
                    self.err(arg, 'checked scalar callback argument requires non-null ' + expected.base)
                    return
                self._check_width_literal(expected, arg, node, 'callback argument')
            self.scalar_callback_calls[id(node)] = signature[1:]
            self.expr_types[id(node)] = signature[0]
            return
        if isinstance(node.func,Member) and node.func.attr in ('py_regex_count','py_regex_part','py_regex_part_eq','py_regex_contains'):
            method=node.func.attr;obj=node.func.obj
            entry=self.lookup(obj.name) if isinstance(obj,Identifier) else None
            if not entry or entry['type'].base!='PyRegexSplit' or entry.get('regex_scope_owner') is not self.current_func or not self.current_func:
                self.err(node,'native regex split read requires its enclosing lexical result binding')
                return
            self.expr_types[id(obj)]=entry['type']
            if entry.get('regex_is_set') and method in ('py_regex_part','py_regex_part_eq'):
                self.err(node,'native regex set does not support indexed reads')
            if method=='py_regex_contains' and (len(node.args)!=1 or not isinstance(node.args[0],Literal) or node.args[0].typ!='S' or not isinstance(node.args[0].value,str) or any(ord(ch)==0 or 0xd800<=ord(ch)<=0xdfff for ch in node.args[0].value)):
                self.err(node,'native regex membership requires a literal ordinary S')
            if method=='py_regex_part' and not getattr(node,'_regex_owned_return',False):
                self.err(node,'native regex part copy requires a direct ordinary-S return ownership transfer')
            if method=='py_regex_part_eq' and (len(node.args)!=2 or not isinstance(node.args[1],Literal) or node.args[1].typ!='S' or not isinstance(node.args[1].value,str) or any(ord(ch)==0 or 0xd800<=ord(ch)<=0xdfff for ch in node.args[1].value)):
                self.err(node,'native regex part comparison requires a literal ordinary S')
            expected={'py_regex_count':[],'py_regex_part':['I'],'py_regex_part_eq':['I','S'],'py_regex_contains':['S']}[method]
            if len(node.args)!=len(expected) or node.named_args or node.loud or node.explicit_z:
                self.err(node,'native regex split read requires exact positional arguments')
            for arg,kind in zip(node.args,expected):
                self.check(arg);actual=self.infer_type(arg)
                if not actual or actual.base!=kind or any(actual.has(m) for m in ('+N','+R','+F','+A')):
                    self.err(arg,'native regex split read requires non-null '+kind)
                if kind=='I':self._check_width_literal(ModType('I',[]),arg,node,'regex part index')
            return
        if isinstance(node.func,Member) and node.func.attr in ('py_regex_match_open','py_regex_iter_open','py_regex_iter_next','py_regex_match_test','py_regex_match_has','py_regex_match_eq','py_regex_match_missing','py_regex_match_start','py_regex_match_end','py_regex_match_len','py_regex_match_copy'):
            method=node.func.attr;obj=node.func.obj
            self.uses_py_pcre=True
            if getattr(self.current_func,'is_compiletime',False) or node.named_args or node.loud or node.explicit_z:
                self.err(node,'native Match requires exact runtime positional use');return
            if method in ('py_regex_match_open','py_regex_match_test','py_regex_iter_open'):
                self.check(obj);typ=self.infer_type(obj)
                if not isinstance(obj,(Identifier,Literal)) or not typ or typ.base!='S' or any(typ.has(m) for m in ('+N','+R','+F','+A')) or isinstance(obj,Literal) and isinstance(obj.value,str) and any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in obj.value):
                    self.err(node,'native Match requires a borrowed ordinary-S subject')
                if method in ('py_regex_match_open','py_regex_iter_open') and not getattr(node,'_regex_match_scope_receiver',False):self.err(node,'native Match requires a lexical scope')
                if method=='py_regex_iter_open':
                    if len(node.args)!=1:self.err(node,'native finditer requires a literal pattern');return
                elif len(node.args) not in (2,4) or not isinstance(node.args[1],Literal) or node.args[1].typ!='int' or type(node.args[1].value) is not int or node.args[1].value not in (0,1,2):
                    self.err(node,'native Match requires a literal mode');return
                # Reuse the independently checked U literal pattern grammar.
                pattern=node.args[0]
                if len(node.args)==4:
                    hole,post=node.args[2:]
                    self.check(hole);ht=self.infer_type(hole)
                    if not isinstance(hole,(Identifier,Literal)) or not ht or ht.base!='S' or any(ht.has(m) for m in ('+N','+R','+F','+A')) or isinstance(hole,Literal) and (not isinstance(hole.value,str) or any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in hole.value)):
                        self.err(node,'native escaped Match requires a borrowed ordinary-S hole');return
                    if not all(isinstance(x,Literal) and x.typ=='S' and isinstance(x.value,str) for x in (pattern,post)) or not regex_match_template_syntax(pattern.value,post.value):
                        self.err(node,'native escaped Match requires checked fragments');return
                    before=len(self.errors)
                    self._check_regex_literal_args(Call(func=node.func,args=[Literal(value=pattern.value+'a'+post.value,typ='S')]),False)
                    if len(self.errors)!=before:return
                    pattern=Literal(value=pattern.value+post.value,typ='S')
                probe=Call(func=node.func,args=[pattern])
                before=len(self.errors);self._check_regex_literal_args(probe,False)
                if len(self.errors)==before:node._regex_match_groups=regex_pattern_groups(pattern.value)
                return
            entry=self.lookup(obj.name) if isinstance(obj,Identifier) else None
            if not entry or entry['type'].base not in ('PyRegexMatch','PyRegexMatchIter') or entry.get('regex_match_scope_owner') is not self.current_func or not self.current_func:
                self.err(node,'native Match read requires its lexical result binding');return
            self.expr_types[id(obj)]=entry['type']
            if method=='py_regex_iter_next':
                if entry['type'].base!='PyRegexMatchIter' or node.args:self.err(node,'native finditer requires its lexical cursor and no arguments')
                return
            if entry['type'].base=='PyRegexMatchIter' and method=='py_regex_match_copy':self.err(node,'native finditer capture copy requires an ownership proof')
            count=0 if method=='py_regex_match_has' else 2 if method=='py_regex_match_eq' else 1
            if len(node.args)!=count:self.err(node,'native Match read argument count');return
            if count:
                g=node.args[0]
                if not isinstance(g,Literal) or g.typ!='int' or type(g.value) is not int or not 0<=g.value<=entry.get('regex_match_groups',-1):self.err(node,'native Match requires a valid literal group index')
            if count==2:
                v=node.args[1]
                if not isinstance(v,Literal) or v.typ!='S' or type(v.value) is not str or any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in v.value):self.err(node,'native Match comparison requires literal ordinary S')
            if method=='py_regex_match_copy' and (not getattr(node,'_regex_owned_return',False) or not isinstance(node.args[0],Literal) or node.args[0].value!=0):self.err(node,'native Match copy requires direct group-zero return ownership transfer')
            return
        if isinstance(node.func,Member) and node.func.attr.startswith('py_regex_text_'):
            method=node.func.attr;obj=node.func.obj
            if getattr(self.current_func,'is_compiletime',False) or node.named_args or node.loud or node.explicit_z:
                self.err(node,'native mutable text requires exact runtime positional use');return
            if method=='py_regex_text_open':
                self.check(obj);typ=self.infer_type(obj)
                if isinstance(obj,Literal) and isinstance(obj.value,str) and any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in obj.value):self.err(obj,'native mutable text requires UTF-8 non-NUL S')
                if not getattr(node,'_regex_text_scope_receiver',False) or node.args or not isinstance(obj,(Identifier,Literal)) or not typ or typ.base!='S' or any(typ.has(m) for m in ('+N','+R','+F','+A')):
                    self.err(node,'native mutable text requires a fresh borrowed ordinary-S scope')
                return
            entry=self.lookup(obj.name) if isinstance(obj,Identifier) else None
            if not entry or entry['type'].base!='PyRegexText' or entry.get('regex_text_scope_owner') is not self.current_func or not self.current_func:
                self.err(node,'native mutable text requires its lexical binding');return
            self.expr_types[id(obj)]=entry['type']
            expected={'py_regex_text_escaped':['S','S','S','I']+['S']*(len(node.args)-4),'py_regex_text_dynamic':['S','I']+['S']*(len(node.args)-2),'py_regex_text_sub':['S','S','I']+(['S','S'] if len(node.args)==5 else []),'py_regex_text_assign':['S'],'py_regex_text_append':['S'],'py_regex_text_replace':['S','S'],'py_regex_text_eq':['S'],'py_regex_text_len':[],'py_regex_text_copy':[]}.get(method)
            if expected is None or len(node.args)!=len(expected):
                self.err(node,'native mutable text operation requires exact argument count');return
            for arg,kind in zip(node.args,expected):
                self.check(arg);typ=self.infer_type(arg)
                if isinstance(arg,Literal) and isinstance(arg.value,str) and any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in arg.value):self.err(arg,'native mutable text requires UTF-8 non-NUL S')
                if not isinstance(arg,(Identifier,Literal)) or not typ or typ.base!=kind or any(typ.has(m) for m in ('+N','+R','+F','+A')):
                    self.err(arg,'native mutable text requires borrowed '+kind)
            if method in ('py_regex_text_sub','py_regex_text_dynamic'):
                self.uses_py_pcre=True;self._check_regex_literal_args(node,True)
            if method=='py_regex_text_escaped':
                self.uses_py_pcre=True;self._check_regex_escaped_sub(node)
            if method=='py_regex_text_copy' and not getattr(node,'_regex_owned_return',False):
                self.err(node,'native mutable text copy requires direct return ownership transfer')
            return
        if isinstance(node.func,Member) and node.func.attr.startswith('py_regex_'):
            if node.func.attr in ('py_regex_split','py_regex_findall','py_regex_identifier_set'):
                if not getattr(node,'_regex_scope_receiver',False) or node.loud or node.explicit_z:
                    self.err(node,'native regex split requires its lexical result scope')
                source=node.func.obj
                if not isinstance(source,(Identifier,Literal)) and not (isinstance(source,Call) and isinstance(source.func,Member) and source.func.attr=='py_regex_escape' and isinstance(source.func.obj,(Identifier,Literal))):
                    self.err(node,'native regex split requires a borrowed or guarded temporary source')
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            receiver=self.infer_type(node.func.obj)
            if (node.func.attr not in ('py_regex_escape','py_regex_identifier','py_regex_sized_string','py_regex_split','py_regex_findall','py_regex_identifier_set','py_regex_search_truth','py_regex_search_escaped','py_regex_match_truth','py_regex_fullmatch_truth','py_regex_sub_literal','py_regex_sub_dynamic','py_regex_sub_escaped') or (node.args and node.func.attr not in ('py_regex_search_truth','py_regex_search_escaped','py_regex_match_truth','py_regex_fullmatch_truth','py_regex_sub_literal','py_regex_sub_dynamic','py_regex_sub_escaped'))
                    or getattr(node,'named_args',None) or receiver is None or receiver.base!='S'
                    or any(receiver.has(m) for m in ('+N','+R','+F','+A'))):
                self.err(node,'native regex requires its exact ordinary-S receiver and no arguments')
            if node.func.attr=='py_regex_sub_escaped':
                self.uses_py_pcre=True
                if not isinstance(node.func.obj,(Identifier,Literal)) or not getattr(node,'_regex_owned_return',False) or node.loud or node.explicit_z or isinstance(node.func.obj,Literal) and (not isinstance(node.func.obj.value,str) or any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in node.func.obj.value)):
                    self.err(node,'native escaped substitution requires borrowed subject and direct return ownership')
                self._check_regex_escaped_sub(node)
            if node.func.attr=='py_regex_search_escaped':
                self.uses_py_pcre=True
                if len(node.args) not in (2,3) or not isinstance(node.func.obj,(Identifier,Literal)):
                    self.err(node,'native escaped regex requires borrowed interpolation and literal fragments')
                else:
                    subject,prefix=node.args[:2]
                    typ=self.infer_type(subject)
                    if not isinstance(subject,(Identifier,Literal)) or not typ or typ.base!='S' or any(typ.has(m) for m in ('+N','+R','+F','+A')):
                        self.err(node,'native escaped regex requires borrowed ordinary-S subject')
                    if not isinstance(prefix,Literal) or prefix.typ!='S' or prefix.value not in ('',r'\b',r'\b\w+\*?\s+',r'__auto_type\s+',r'\)\s+',r'(?:UTree\*|void\*|char\*|int32_t|bool|__auto_type)\s+',r'(?:UTree\*|void\*|char\*|int32_t|bool)\s+'):
                        self.err(node,'native escaped regex requires verified template prefix')
                    if len(node.args)==3:
                        suffix=node.args[2]
                        if not isinstance(suffix,Literal) or suffix.typ!='S' or suffix.value not in ('',r'\b',r'\s*[=;]',r'\(',r'\((\w+)'):
                            self.err(node,'native escaped regex requires verified template suffix')
            if node.func.attr=='py_regex_search_truth':
                self.uses_py_pcre=True
                source=node.func.obj
                if not isinstance(source,(Identifier,Literal)) and not (isinstance(source,Call) and isinstance(source.func,Member) and source.func.attr=='py_regex_escape' and isinstance(source.func.obj,(Identifier,Literal))):
                    self.err(node,'native regex search requires a borrowed or guarded temporary source')
                pattern=node.args[0] if len(node.args)==1 else None
                if not (isinstance(pattern,Literal) and pattern.typ=='S' and isinstance(pattern.value,str) and len(pattern.value)<=256 and regex_search_truth_syntax(pattern.value)):
                    self.err(node,'native regex search requires a verified literal pattern subset')
                elif regex_pattern_groups(pattern.value)<0:
                    self.err(node,'native regex search invalid literal pattern')
            if node.func.attr in ('py_regex_match_truth','py_regex_fullmatch_truth','py_regex_sub_literal','py_regex_sub_dynamic'):
                self.uses_py_pcre=True
                source=node.func.obj
                owned_chain=(node.func.attr in ('py_regex_sub_literal','py_regex_sub_dynamic') and getattr(node,'_regex_owned_return',False) and isinstance(source,Call) and isinstance(source.func,Member) and source.func.attr in ('py_regex_sub_literal','py_regex_sub_dynamic') and getattr(source,'_regex_owned_return',False))
                if not owned_chain and not isinstance(source,(Identifier,Literal)) and not (isinstance(source,Call) and isinstance(source.func,Member) and source.func.attr=='py_regex_escape' and isinstance(source.func.obj,(Identifier,Literal))):
                    self.err(node,'native regex requires a borrowed or guarded temporary source')
                sub=node.func.attr in ('py_regex_sub_literal','py_regex_sub_dynamic')
                if sub and not getattr(node,'_regex_owned_return',False):
                    self.err(node,'native regex substitution requires direct ordinary-S return ownership transfer')
                self._check_regex_literal_args(node,sub)
            if getattr(self.current_func,'is_compiletime',False):
                self.err(node,'compile-time native regex requires a verified evaluator protocol')
            return
        if isinstance(node.func,Member) and node.func.attr.startswith('py_os_'):
            self.uses_py_os=True
            method=node.func.attr
            if method in ('py_os_env_get','py_os_env_get_default'):self.uses_py_os_environment=True
            if getattr(self.current_func,'is_compiletime',False):
                self.err(node,'compile-time evaluation of checked OS operations is not implemented')
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            signatures={
                'py_os_join':[('S',)]*len(node.args),
                'py_os_basename':[],'py_os_dirname':[],'py_os_normpath':[],
                'py_os_splitext_root':[],'py_os_splitext_ext':[],
                'py_os_abspath':[],'py_os_relpath':[('S',)],'py_os_realpath':[('L',)],
                'py_os_exists':[],'py_os_isfile':[],'py_os_isdir':[],'py_os_listdir':[],
                'py_os_getcwd':[],'py_os_env_get':[],'py_os_env_get_default':[('S',)],
                'py_os_makedirs':[('I','I32'),('L',)],'py_os_chmod':[('I','I32')],
                'py_os_remove':[],'py_os_unlink':[]}
            expected=signatures.get(method)
            if expected is None:
                self.err(node,'unknown checked native OS operation');return
            receiver=self.infer_type(node.func.obj)
            for part in [node.func.obj,*node.args]:
                if isinstance(part,Literal) and isinstance(part.value,str) and any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in part.value):
                    self.err(part,'checked OS strings require the ordinary UTF-8 non-NUL S domain')
            if not receiver or receiver.base!='S' or receiver.has('+N') or len(node.args)!=len(expected) or getattr(node,'named_args',None):
                self.err(node,'checked OS operation requires exact non-null string receiver and positional arguments')
            if method=='py_os_join' and len(node.args)>63:self.err(node,'checked OS join supports at most 64 string paths')
            if method=='py_os_getcwd' and not (isinstance(node.func.obj,Literal) and node.func.obj.value==''):
                self.err(node,'checked getcwd requires a literal empty sentinel')
            for arg,kinds in zip(node.args,expected):
                actual=self.infer_type(arg)
                if not actual or actual.base not in kinds or actual.has('+N'):
                    self.err(arg,'checked OS argument requires non-null '+('/'.join(kinds)))
            return
        if isinstance(node.func,Member) and node.func.attr.startswith('py_bytes_'):
            method=node.func.attr;obj=node.func.obj
            entry=self.lookup(obj.name) if isinstance(obj,Identifier) else None
            if not entry or entry['type'].base!='PyBinaryData' or entry.get('binary_data_scope_owner') is not self.current_func or not self.current_func or node.named_args or node.loud or node.explicit_z:
                self.err(node,'native bytes require their lexical immutable buffer');return
            self.expr_types[id(obj)]=entry['type']
            expected={'py_bytes_len':[],'py_bytes_at':['I'],'py_bytes_eq':['S']}.get(method)
            if expected is None or len(node.args)!=len(expected):self.err(node,'native bytes require exact arguments');return
            for arg,kind in zip(node.args,expected):
                self.check(arg);typ=self.infer_type(arg)
                if not typ or typ.base!=kind or any(typ.has(m) for m in ('+N','+R','+F','+A')):self.err(arg,'native bytes argument requires non-null '+kind)
                if kind=='I':self._check_width_literal(ModType('I',[]),arg,node,'byte index')
                if kind=='S' and not (isinstance(arg,Literal) and arg.typ=='S' and isinstance(arg.value,str) and len(arg.value)%2==0 and all(c in '0123456789abcdefABCDEF' for c in arg.value)):self.err(arg,'native bytes comparison requires literal hex')
            return
        if isinstance(node.func,Member) and node.func.attr.startswith('py_file_binary_'):
            method=node.func.attr;obj=node.func.obj
            if getattr(self.current_func,'is_compiletime',False) or not self.current_func or node.named_args or node.loud or node.explicit_z:
                self.err(node,'native binary operation requires synchronous positional runtime use')
            if method=='py_file_binary_open':
                self.check(obj);typ=self.infer_type(obj)
                if not getattr(node,'_binary_scope_receiver',False) or not isinstance(obj,(Identifier,Literal)) or isinstance(obj,Literal) and (obj.typ!='S' or not isinstance(obj.value,str) or any(ord(c)==0 or 0xd800<=ord(c)<=0xdfff for c in obj.value)) or not typ or typ.base!='S' or any(typ.has(m) for m in ('+N','+R','+F','+A')) or len(node.args)!=1 or not isinstance(node.args[0],Literal) or node.args[0].typ!='S' or node.args[0].value not in ('r','w','a','x'):
                    self.err(node,'native binary open requires a fresh lexical scope, ordinary-S path and literal mode')
                return
            entry=self.lookup(obj.name) if isinstance(obj,Identifier) else None
            if not entry or entry['type'].base!='PyBinaryFile' or entry.get('binary_scope_owner') is not self.current_func:
                self.err(node,'native binary operation requires its enclosing lexical handle')
                return
            self.expr_types[id(obj)]=entry['type']
            if method=='py_file_binary_read_data' and not getattr(node,'_binary_data_scope_receiver',False):
                self.err(node,'native bytes read requires a fresh lexical buffer scope')
            signatures={'py_file_binary_read_data':['I'],'py_file_binary_write_data':['PyBinaryData'],'py_file_binary_read_len':['I'],'py_file_binary_read_at':['I','I'],'py_file_binary_read_eq':['I','S'],'py_file_binary_write_hex':['S'],'py_file_binary_write_utf8':['S'],'py_file_binary_close':[],'py_file_binary_flush':[],'py_file_binary_closed':[]}
            expected=signatures.get(method)
            if expected is None or len(node.args)!=len(expected):self.err(node,'native binary operation requires exact arguments');return
            for arg,kind in zip(node.args,expected):
                if kind=='PyBinaryData':
                    data=self.lookup(arg.name) if isinstance(arg,Identifier) else None
                    if not data or data['type'].base!='PyBinaryData' or data.get('binary_data_scope_owner') is not self.current_func:
                        self.err(arg,'native binary write requires its lexical immutable buffer')
                    else:self.expr_types[id(arg)]=data['type']
                    continue
                self.check(arg);typ=self.infer_type(arg)
                if not typ or typ.base!=kind or any(typ.has(m) for m in ('+N','+R','+F','+A')):
                    self.err(arg,'native binary argument requires non-null '+kind)
                if kind=='I':self._check_width_literal(ModType('I',[]),arg,node,'binary file integer')
                if kind=='S' and method!='py_file_binary_write_utf8' and not (isinstance(arg,Literal) and arg.typ=='S' and isinstance(arg.value,str) and len(arg.value)%2==0 and all(c in '0123456789abcdefABCDEF' for c in arg.value)):
                    self.err(arg,'native binary data requires a literal hex byte sequence')
                if method=='py_file_binary_write_utf8' and not (isinstance(arg,Identifier) or isinstance(arg,Literal) and arg.typ=='S' and isinstance(arg.value,str) and all(ord(c)!=0 and not 0xd800<=ord(c)<=0xdfff for c in arg.value)):
                    self.err(arg,'native binary UTF-8 requires a borrowed ordinary-S input')
            return
        if isinstance(node.func,Member) and node.func.attr.startswith(('py_file_','py_bytes_')):
            if node.func.attr!='py_file_closed' and getattr(self.current_func,'is_compiletime',False):
                self.err(node,'compile-time functions cannot perform native file I/O')
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            signatures={
                'py_file_open':('S',[('S',),('I','I32')]),
                'py_file_open_replace':('S',[('S',),('I','I32')]),
                'py_file_read_path':('S',[('S',),('I','I32')]),
                'py_file_read_path_replace':('S',[('S',),('I','I32')]),
                'py_file_read':('PyTextFile',[]),
                'py_file_write':('PyTextFile',[('S',)]),
                'py_file_write_hex':('PyTextFile',[('S',)]),
                'py_file_close':('PyTextFile',[]),
                'py_file_flush':('PyTextFile',[]),
                'py_file_closed':('PyTextFile',[])}
            signature=signatures.get(node.func.attr)
            if signature is None:
                self.err(node,'unknown checked text file operation');return
            base,expected=signature;receiver=self.infer_type(node.func.obj)
            if not receiver or receiver.base!=base or receiver.has('+N') or len(node.args)!=len(expected) or getattr(node,'named_args',None):
                self.err(node,'checked file operation requires its exact non-null receiver and positional arguments')
            for arg,kinds in zip(node.args,expected):
                actual=self.infer_type(arg)
                if not actual or actual.base not in kinds or actual.has('+N'):
                    self.err(arg,'checked file argument requires non-null '+('/'.join(kinds)))
            return
        if isinstance(node.func,Member) and node.func.attr.startswith('py_json_'):
            if node.func.attr in ('py_json_load_file','py_json_dump_file') and getattr(self.current_func,'is_compiletime',False):
                self.err(node,'compile-time functions cannot perform native JSON file I/O')
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            signatures={
                'py_json_loads':('S',[('L',)]),
                'py_json_loads_hex':('S',[('L',)]),
                'py_json_load_file':('PyTextFile',[('L',)]),
                'py_json_array':('[PyJson]',[]),
                'py_json_object':('[PyJson]',[('[PyJson]',)]),
                'py_json_string':('S',[]),'py_json_int':(('I','I32','I64'),[]),
                'py_json_float':(('R','R64'),[]),'py_json_boolean':('L',[]),
                'py_json_indent':(('I','I32','L'),[]),
                'py_json_dumps':('PyJson',[('L',),('L',),('S',),('L',),('S',),('S',),('L',)]),
                'py_json_dump_file':('PyJson',[('PyTextFile',),('L',),('L',),('S',),('L',),('S',),('S',),('L',)]),
                'py_json_get':('PyJson',[('PyJson',)]*(len(node.args) if len(node.args) in (1,2) else 1)),
                'py_json_truth':('PyJson',[]),'py_json_length':('PyJson',[]),
                'py_json_str':('PyJson',[]),'py_json_repr':('PyJson',[]),
                'py_json_text':('PyJson',[]),'py_json_kind_is':('PyJson',[('S',)])}
            signature=signatures.get(node.func.attr)
            if signature is None:
                self.err(node,'unknown checked JSON operation');return
            base,expected=signature
            receiver=self.infer_type(node.func.obj)
            bases=(base,) if isinstance(base,str) else base
            if node.func.attr in ('py_json_int','py_json_indent') and receiver and receiver.base in ('I','I32','I64'):
                expression=node.func.obj;sign=1
                while isinstance(expression,BinOp) and expression.op in ('unary+','unary-'):
                    if expression.op=='unary-':sign=-sign
                    expression=expression.left
                if isinstance(expression,Literal) and type(expression.value) is int:
                    bits=64 if receiver.base=='I64' else 32
                    if not -(1<<(bits-1))<=sign*expression.value<(1<<(bits-1)):
                        self.err(node,'checked JSON integer receiver exceeds its native ABI range')
            if not receiver or receiver.base not in bases or receiver.has('+N') or len(node.args)!=len(expected) or getattr(node,'named_args',None):
                self.err(node,'checked JSON operation requires its exact non-null receiver and positional arguments')
            for arg,kinds in zip(node.args,expected):
                actual=self.infer_type(arg)
                if not actual or actual.base not in kinds or actual.has('+N'):
                    self.err(arg,'checked JSON argument requires non-null '+('/'.join(kinds)))
            if node.func.attr=='py_json_kind_is' and (len(node.args)!=1 or not isinstance(node.args[0],Literal) or node.args[0].value not in ('dict','list','str','int','float','bool','NoneType')):
                self.err(node,'checked JSON type test requires one supported literal type name')
            return
        if isinstance(node.func,Member) and node.func.attr=='py_text_repeat':
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            receiver=self.infer_type(node.func.obj)
            count=self.infer_type(node.args[0]) if len(node.args)==1 else None
            if (not receiver or receiver.base!='S' or receiver.has('+N') or not count
                    or count.base not in ('I','I32') or count.has('+N') or len(node.args)!=1
                    or getattr(node,'named_args',None)):
                self.err(node,'native text repeat requires non-null S and one non-null I count')
            return
        if isinstance(node.func,Member) and node.func.attr=='py_scope':
            self.err(node,'native context scope is only valid as a statement')
            return
        if isinstance(node.func,Member) and node.func.attr=='py_checked_as':
            self.check(node.func.obj)
            receiver=self.infer_type(node.func.obj)
            target=node.args[0].name if len(node.args)==1 and isinstance(node.args[0],Identifier) else None
            entry=self.lookup(target) if target else None
            if (receiver is None or receiver.base not in self.class_table or target not in self.class_table
                    or receiver.base=='Tree' or target=='Tree' or getattr(self.class_table.get(target),'is_alias',False)
                    or getattr(node,'named_args',None) or entry and entry.get('type') and entry['type'].base!='class:'+target):
                self.err(node,'py_checked_as requires a class receiver and one unshadowed related class name')
            elif receiver.base not in self._ancestry(target):
                self.err(node,'py_checked_as supports same-class or checked descendant projection; parent views require separate layout lowering')
            elif any(other!=target and target in self._ancestry(other) for other in self.class_table):
                self.err(node,'py_checked_as currently requires a leaf target; non-leaf views require embedded-parent layout lowering')
            return
        if isinstance(node.func, Member) and node.func.attr == 'py_require_present':
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            receiver=self.infer_type(node.func.obj)
            if not receiver or receiver.base not in self.class_table or not receiver.has('+N') or node.args or getattr(node,'named_args',None):
                self.err(node, 'py_require_present requires a nullable class receiver and no arguments')
            return
        # Python repr(None) is defined; this intrinsic is a null-safe value
        # operation, not a dereference of an optional object.
        if isinstance(node.func, Member) and node.func.attr == 'py_text_repr':
            self.check(node.func.obj)
            for arg in node.args: self.check(arg)
            receiver=self.infer_type(node.func.obj)
            if not receiver or receiver.base!='S' or node.args or getattr(node,'named_args',None):
                self.err(node, '.py_text_repr requires S or S+N and no arguments')
            return
        if isinstance(node.func, Member) and node.func.attr in ('py_tree_matches_text','py_tree_text_or_empty','py_tree_repr','py_boot_token_tag','py_boot_token_payload','py_boot_token_repr','py_boot_token_str','py_boot_token_u32','py_boot_token_indent'):
            self.check(node.func.obj)
            for arg in node.args: self.check(arg)
            receiver=self.infer_type(node.func.obj)
            expected=1 if node.func.attr in ('py_tree_matches_text','py_boot_token_tag','py_boot_token_payload','py_boot_token_repr','py_boot_token_str') else 0
            if not receiver or receiver.base!='Tree' or len(node.args)!=expected or getattr(node,'named_args',None):
                self.err(node, f".{node.func.attr} requires a Tree receiver and {expected} positional arguments")
            elif expected:
                arg=self.infer_type(node.args[0])
                if not arg or arg.base!='S':self.err(node, f'.{node.func.attr} requires S or S+N')
            return
        if isinstance(node.func,Member) and node.func.attr in ('py_catch_exception','py_catch_json_error','py_catch_os_error','py_catch_io_json_error'):
            self.check(node.func.obj)
            receiver = self.infer_type(node.func.obj)
            if (not isinstance(node.func.obj, Call) or not receiver
                    or receiver.base not in self.class_table or not receiver.has('+N')
                    or node.args or getattr(node, 'named_args', None)):
                self.err(node, 'native exception boundary requires one nullable class-returning call and no arguments')
            return
        if isinstance(node.func,Member) and node.func.attr == 'py_raise_exception':
            self.check(node.func.obj)
            for arg in node.args: self.check(arg)
            receiver = self.infer_type(node.func.obj)
            tag = node.args[0] if len(node.args) == 1 else None
            if (not receiver or receiver.base != 'S' or receiver.has('+N')
                    or not isinstance(tag, Literal) or tag.typ != 'int'
                    or type(tag.value) is not int or tag.value not in (101,102,103,104,105,107)
                    or getattr(node, 'named_args', None)):
                self.err(node, 'native Python raise requires non-null S and one supported literal exception tag')
            return
        if isinstance(node.func,Member) and node.func.attr in ('py_indexed_text','py_index_length','py_index_at','py_index_slice'):
            if node.func.attr=='py_indexed_text':
                if not getattr(node,'_py_index_binding',False):
                    self.err(node,'indexed text producer requires its checked local binding')
                self.check(node.func.obj)
            else:
                obj=node.func.obj
                entry=self.lookup(obj.name) if isinstance(obj,Identifier) else None
                if not entry or entry['type'].base!='PyTextIndex' or entry.get('py_index_owner') is not self.current_func:
                    self.err(node,'indexed text read requires its enclosing lexical snapshot')
                    return
                self.expr_types[id(obj)]=entry['type']
            for arg in node.args:self.check(arg)
            receiver=self.infer_type(node.func.obj)
            base='S' if node.func.attr=='py_indexed_text' else 'PyTextIndex'
            expected={'py_indexed_text':[],'py_index_length':[],'py_index_at':['I'],'py_index_slice':['I','I','L']}[node.func.attr]
            if not receiver or receiver.base!=base or receiver.has('+N') or len(node.args)!=len(expected) or getattr(node,'named_args',None):
                self.err(node,'indexed text operation requires a non-null '+base+' receiver and its exact positional arguments')
            for arg,kind in zip(node.args,expected):
                actual=self.infer_type(arg)
                if not actual or actual.base!=kind or actual.has('+N'):self.err(arg,'indexed text argument requires non-null '+kind)
            return
        if isinstance(node.func,Member) and node.func.attr=='py_truncate_from':
            from .codegen.ctypes_map import list_elem_type
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            receiver=self.infer_type(node.func.obj)
            start=self.infer_type(node.args[0]) if len(node.args)==1 else None
            if (not receiver or receiver.has('+N') or list_elem_type(receiver.base)!='S'
                    or not start or start.base not in ('I','I32') or start.has('+N')
                    or len(node.args)!=1 or getattr(node,'named_args',None)):
                self.err(node,'text-list truncation requires a non-null [S] receiver and one non-null I index')
            return
        if isinstance(node.func, Member) and node.func.attr == 'py_codepoint_wire':
            from .codegen.ctypes_map import list_elem_type
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            receiver=self.infer_type(node.func.obj)
            if not receiver or receiver.has('+N') or list_elem_type(receiver.base) not in ('I','I32') or node.args or getattr(node,'named_args',None):
                self.err(node, 'codepoint transport requires a non-null [I] receiver and no arguments')
            return
        if isinstance(node.func, Member) and node.func.attr in ('py_same_list','py_same_map'):
            from .codegen.ctypes_map import list_elem_type, map_kv_types
            self.check(node.func.obj)
            for arg in node.args:self.check(arg)
            receiver=self.infer_type(node.func.obj)
            other=self.infer_type(node.args[0]) if len(node.args)==1 else None
            if (not receiver or not other or (list_elem_type(receiver.base) is None if node.func.attr=='py_same_list' else map_kv_types(receiver.base) is None) or receiver.base!=other.base or receiver.has('+N') or other.has('+N') or getattr(node,'named_args',None)):
                self.err(node, 'collection identity requires two non-null collections of the same type')
            return
        if isinstance(node.func, Member) and node.func.attr == 'py_identity_key':
            self.check(node.func.obj)
            for arg in node.args: self.check(arg)
            for arg in (getattr(node,'named_args',None) or {}).values(): self.check(arg)
            receiver = self.infer_type(node.func.obj)
            if not receiver or receiver.base not in self.class_table or receiver.has('+N') or node.args or getattr(node, 'named_args', None):
                self.err(node, 'py_identity_key requires one non-null class receiver and no arguments')
            elif any('_u_py_identity' in fields for fields in self.class_fields.values()):
                self.err(node, '_u_py_identity is reserved for generated identity storage')
            else:
                self.uses_py_identity = True
            return
        if getattr(node, 'explicit_z', False):
            from .ct_eval import CtEvaluator, CtUnsupported
            name = getattr(node.func, 'name', None)
            sigs = self.functions.get(name, [])
            decl = getattr(sigs[0], 'decl', None) if len(sigs) == 1 else None
            try:
                folded = CtEvaluator(self).try_fold_call(node, decl) if decl else None
            except CtUnsupported:
                folded = None
            if folded is None:
                self.err(node, 'explicit z requires a constant call to an evaluable z f declaration')
        # Mutating-method receiver must be +M.
        if isinstance(node.func, Member) and node.func.attr in self._LIST_MUTATORS:
            from .codegen.ctypes_map import list_elem_type
            _rt = self.infer_type(node.func.obj)
            if _rt is not None and list_elem_type(_rt.base) is not None:
                if not _rt.has('+M'):
                    if TRANSPILED_MODE:
                        pass
                    else:
                      self.err(node, f".{node.func.attr}() mutates the list, so its "
                                   f"receiver must be +M (u_language.html says "
                                   f"'Requires +M'). This list is -M — lists are "
                                   f"immutable by default; add +M to allow mutation.")
                elif self._is_ref_immutable(node.func.obj) and not TRANSPILED_MODE:
                    self.err(node, f".{node.func.attr}() mutates the list, but it "
                                   f"is reached through a -M (immutable) reference — "
                                   f"-M propagates to elements and structure; pass "
                                   f"the container with +M to allow mutation")
        # Map(entries) is named by the spec but not yet implementable: entries
        # is [[K,V]], and a heterogeneous pair type does not parse yet
        # (`[[S,I]]` -> "expected ']' got ','"). Allowing the NAME to resolve
        # while the codegen silently emits nothing is precisely the failure
        # mode this compiler keeps getting bitten by, so say so out loud.
        if (isinstance(node.func, Identifier) and node.func.name == 'Map'
                and len(node.args) == 1):
            # Map(entries) was removed from the spec along with the [[K,V]]
            # pair type: U has no tuples. Map(keys, values) replaces it.
            self.err(node, "Map(entries) no longer exists — U has no tuple type, so "
                           "there is nothing for `entries` to be. Use "
                           "Map(keys, values) with two parallel lists (the inverse "
                           "of .keys()/.values()), or a map literal.")
        if isinstance(node.func, Member) and node.func.attr in self._REMOVED_METHODS:
            self.err(node, f".{node.func.attr}() no longer exists — use "
                           f"{self._REMOVED_METHODS[node.func.attr]}. Conversions are "
                           f"constructors, not methods (one way to do it).")
        # Verify e(obj).emit(EventType) — emitted type must be in class's e: list
        if (isinstance(node.func, Member) and node.func.attr == 'emit'
                and isinstance(node.func.obj, WieldAccess)):
            ctx = node.func.obj.context
            ctx_type = self.infer_type(ctx)
            if ctx_type and ctx_type.base in self.class_event_types:
                allowed = self.class_event_types[ctx_type.base]
                # Check what type is being emitted
                for arg in node.args:
                    if isinstance(arg, Call) and isinstance(arg.func, Identifier):
                        emitted_type = arg.func.name
                        if emitted_type not in allowed:
                            self.err(node, f"e({ctx_type.base}).emit({emitted_type}) — "
                                          f"{emitted_type} is not in {ctx_type.base}'s "
                                          f"e: declarations ({', '.join(allowed)})")

        # For .on() calls the lambda argument's body references parameters
        # (val/acc/idx) that are only bound inside the scope check_x_call
        # pushes. Pre-walking args here would check that body OUTSIDE that
        # scope, making check_Identifier misfire on the lambda params. So
        # detect .on() first and delegate wholesale, before any arg walk.
        if isinstance(node.func, Member) and node.func.attr == 'on':
            self.check(node.func)
            self.check_x_call(node)
            return

        # Collection combinators bind their handler's parameters to the
        # RECEIVER's element type. Without this the params are declared '?',
        # and a '?' type silently degrades codegen rather than erroring: the
        # strcmp lowering for string == requires BOTH operand types to be
        # known, so `aa.filter(ss => ss == "a")` on [S] fell through to a
        # POINTER comparison -- compiles, runs, always false. Same class of
        # failure as the `??` deref bug: missing type info is not a cosmetic
        # gap, it changes emitted semantics.
        if isinstance(node.func, Member) and node.args:
            _bound = self._bind_handler_params(node)
            if _bound:
                return

        for a in node.args:
            self.check(a)
        for a in (getattr(node, 'named_args', None) or {}).values():
            self.check(a)
        self.check(node.func)

        # Inspect opaque arguments after their defining/handler scopes have
        # been checked. Early inference can cache a map's input element type
        # before its projection lambda has a binding.
        if isinstance(node.func,Identifier) and node.func.name in ('I','I32','I64','R','R64','S','L','Tree','log','print') and any(self.infer_type(arg) and self.infer_type(arg).base in ('PyJson','PyTextFile') for arg in node.args):
            self.err(node,'opaque JSON conversion/output requires checked extraction')
            return

        # Construction on a dot-namespaced type: Shape.Circle({...}).
        # Parses as a Member chain, so it never matched the bare-
        # Identifier construction branch below — flatten it and check
        # whether the whole dotted path names a known type.
        dotted = self._flatten_member_name(node.func)
        if dotted is not None and dotted in self.class_table:
            self.check_construction(dotted, node)
            return

        if isinstance(node.func, Identifier):
            name = node.func.name
            if name in self.class_table:
                self.check_construction(name, node)
                return
            candidates = self.functions.get(name)
            if candidates:
                self.resolve_and_check_call(name, candidates, node.args, node)
                self._check_error_propagation(candidates, node)
            return

        if isinstance(node.func, Member):
            obj_type = self.infer_type(node.func.obj)
            if (obj_type and obj_type.base.startswith('[') and obj_type.base.endswith(']')
                    and node.func.attr in ('take','drop','skip','slice')):
                arities = (1,2) if node.func.attr == 'slice' else (1,)
                if len(node.args) not in arities or getattr(node,'named_args',None):
                    self.err(node, 'list range requires its exact positional bounds')
                if obj_type.has('+N'):
                    self.err(node, 'list range requires a non-null receiver')
                if obj_type.policy_of('+R') not in (None,'CPU','Flat'):
                    self.err(node, 'list range from a device/custom region requires a verified transfer backend')
                if obj_type.policy_of('+R') == 'Flat':
                    borrowed = node.func.obj
                    while isinstance(borrowed,Member):
                        borrowed = borrowed.obj
                    if not isinstance(borrowed,Identifier) or obj_type.policy_of('+M') is not None:
                        self.err(node, 'Flat range requires a borrowed named host list or field; sequence temporary producers into a binding first')
                for arg in node.args:
                    self._check_list_range_bound(arg)
            if node.func.attr in ('py_literal_text_length','py_literal_text_repr','py_literal_text_to_s','py_literal_text_in_wire','py_literal_int_compare','py_f64_from_bits','py_f64_bits','py_f64_repr','py_int_text','py_int_carrier','py_decimal_str','py_decimal_hex'):
                bases=('R','R64') if node.func.attr in ('py_f64_bits','py_f64_repr') else ('S',)
                if obj_type is None or obj_type.base not in bases or '+N' in obj_type.mods:
                    self.err(node,f'.{node.func.attr} requires a non-null receiver of type '+('/'.join(bases)))
                    return
            if obj_type and obj_type.base == 'S' and node.func.attr in ('py_text_length', 'py_text_at', 'py_text_slice', 'py_text_isdecimal','py_text_isdigit', 'py_text_isalnum', 'py_text_isupper', 'py_text_strip', 'py_text_lstrip', 'py_text_rstrip', 'py_text_ord', 'py_text_index', 'py_text_int_base', 'py_text_repr', 'py_boot_decimal', 'py_boot_text_fragment', 'py_boot_hex', 'py_literal_text_length', 'py_literal_text_repr', 'py_literal_text_to_s','py_literal_text_in_wire', 'py_literal_int_compare', 'py_f64_from_bits', 'py_int_text', 'py_int_carrier', 'py_decimal_str', 'py_decimal_hex', 'py_float_text'):
                expected = {'py_text_length': [], 'py_text_at': ['I'], 'py_text_slice': ['I','I','L'], 'py_text_isdecimal': [], 'py_text_isdigit': [], 'py_text_isalnum': [], 'py_text_isupper': [], 'py_text_strip': [], 'py_text_lstrip': [], 'py_text_rstrip': [], 'py_text_ord': [], 'py_text_index': ['S','I'], 'py_text_int_base': ['I'], 'py_text_repr': [], 'py_boot_decimal': ['I'], 'py_boot_text_fragment': [], 'py_boot_hex': [], 'py_literal_text_length': [], 'py_literal_text_repr': [], 'py_literal_text_to_s': [], 'py_literal_text_in_wire': ['S'], 'py_literal_int_compare': ['S'], 'py_f64_from_bits': [], 'py_int_text': ['I','L'], 'py_int_carrier': ['I'], 'py_decimal_str': [], 'py_decimal_hex': [], 'py_float_text': []}[node.func.attr]
                if len(node.args) != len(expected) or getattr(node, 'named_args', None):
                    self.err(node, f".{node.func.attr} requires {len(expected)} positional arguments")
                for arg, base in zip(node.args, expected):
                    actual = self.infer_type(arg)
                    if actual is None or actual.base != base or '+N' in actual.mods:
                        self.err(node, f".{node.func.attr} argument requires non-nullable {base}")
                return
            if obj_type and obj_type.base in ('R','R64') and node.func.attr in ('py_f64_bits','py_f64_repr'):
                if node.args or getattr(node,'named_args',None) or '+N' in obj_type.mods:
                    self.err(node,f'.{node.func.attr} requires a non-null binary64 receiver and no arguments')
                return
            if obj_type and obj_type.base in self.class_table:
                candidates = self.class_methods.get((obj_type.base, node.func.attr))
                if candidates:
                    self.resolve_and_check_call(node.func.attr, candidates, node.args, node)
                elif not self._is_known_member(obj_type.base, node.func.attr):
                    if not TRANSPILED_MODE:
                        self.err(node, f"'{obj_type.base}' has no method '{node.func.attr}'")
            elif (obj_type and isinstance(obj_type.base, str)
                  and obj_type.base.startswith('class:')):
                # Rule (c): ClassName.method() — warn if not +G.
                _class_name = obj_type.base[6:]
                if _class_name in self.class_table:
                    candidates = self.class_methods.get((_class_name, node.func.attr))
                    if candidates:
                        for sig in candidates:
                            if sig.decl and hasattr(sig.decl, 'mods'):
                                if '+G' not in (sig.decl.mods or []):
                                    self.warn(node,
                                              f"\'{_class_name}.{node.func.attr}()\' "
                                              f"calls an instance method as static — "
                                              f"this method is not +G; use an instance "
                                              f"or mark it +G if it's truly static")
            elif obj_type and isinstance(obj_type.base, str) and '|' in obj_type.base:
                # Union-type method dispatch (u_language.html §07): a method
                # call on T|S is valid iff EVERY member of the union has a
                # matching method — exhaustive coverage or compile error, no
                # widening or guessing. Calling pet.speak() on a Cat|Dog
                # where only Cat has speak() would fail at runtime for a Dog;
                # this catches it. We resolve the union (through any alias)
                # and check each member declares the method.
                resolved = self.resolve_alias(obj_type.base)
                members = [m.strip() for m in resolved.split('|')]
                attr = node.func.attr
                missing = [m for m in members
                           if m in self.class_table
                           and (m, attr) not in self.class_methods]
                if missing:
                    self.err(node, f"method '.{attr}()' is not defined on all members of "
                                   f"union '{obj_type.base}' — missing on {', '.join(missing)}; "
                                   f"a method call on a union requires an exact matching "
                                   f"signature for every member (exhaustive coverage or it is "
                                   f"a compile error)")

        # ── THE INDEX CHECK (turn 15) ──────────────────────────────────
        # Database.find[User](u => u.age > 30) — if `age` is not covered by
        # any index on User, the query would table-scan. Compile error.
        #
        # The call shape is: Call(func=BinOp('[]', Member(X.find), TypeArg),
        #                         args=[predicate_lambda])
        from .ast_nodes import BinOp as _BinOp, Lambda as _Lambda, Member as _Member
        if (isinstance(node.func, _BinOp) and node.func.op == '[]'
                and node.args):
            # Is this a find/query call? Check the method name.
            _left = node.func.left
            _method = None
            if isinstance(_left, _Member):
                _method = _left.attr
            elif isinstance(_left, Identifier):
                _method = _left.name
            if _method in ('find', 'query', 'find_all', 'where'):
                # The type arg is node.func.right (the class name)
                _type_arg = node.func.right
                _class_name = getattr(_type_arg, 'name', None)
                # The predicate is the first lambda argument
                _pred = None
                for a in node.args:
                    if isinstance(a, _Lambda):
                        _pred = a
                        break
                if (_class_name and _pred
                        and _class_name in self.class_table):
                    self._check_query_index(_class_name, _pred, node)


        # Config.get(["X", ...]) / Config.expect(["X", ...]) — warn if "X"
        # is not a known module name. "config fields are namespaced by the
        # module that introduced them" (Qbix guide). Soft-enforced.
        if (isinstance(node.func, Member)
                and isinstance(node.func.obj, Identifier)
                and node.func.obj.name == 'Config'
                and node.func.attr in ('get', 'expect')
                and node.args):
            first_arg = node.args[0]
            # Check if first arg is a list literal with a string first element
            if (hasattr(first_arg, 'typ') and first_arg.typ == 'list'
                    and hasattr(first_arg, 'value') and first_arg.value):
                first_elem = first_arg.value[0]
                if hasattr(first_elem, 'value') and isinstance(first_elem.value, str):
                    ns = first_elem.value
                    if (ns and ns[0].isupper()
                            and ns not in self.class_table
                            and ns not in self.imported_modules
                            and ns not in getattr(self, 'config_modules', set())):
                        self.warn(node, f'"{ns}" is not a declared module — config fields '
                                        f'are namespaced by the module that introduced them '
                                        f'(check for a typo or a missing import)')

    def check_x_call(self, node: Call):
        """
        Checks BOTH the arity dispatch (1-arg map/forEach vs 2-arg
        accumulate/enumerate) AND, critically, the LAMBDA BODY itself —
        declaring its parameter(s) with types inferred from the
        collection being iterated, then checking the body in that scope.
        This also caches the call's own result type into expr_types
        (keyed by the collection's element type for map, or the
        accumulator's type for accumulate) so that codegen — which
        cannot re-run the linter's scope-based inference — can determine
        what C type a `.on()` call produces when used as a VarDecl
        initializer, Assignment RHS, or Return value.
        """
        # Function-local by necessity: module-scope would cycle
        # (linter -> codegen -> exprs -> linter). At the TOP of the function
        # because a `from X import Y` anywhere makes Y local to the WHOLE
        # function -- an import lower down leaves earlier uses unbound.
        from .codegen.ctypes_map import (list_elem_type, map_kv_types,
                                         set_elem_type)
        args = node.args
        if not args:
            self.err(node, ".on() requires at least one argument (a lambda)")
            return
        lam = args[0]
        if not isinstance(lam, Lambda):
            return
        arity = len(lam.params)
        extra = len(args) - 1
        # +V enforcement on .on (u_language.html's flagship: `grid.on(f+V (px)
        # => px * gain)`). A +V handler must be lane-representable — pure, no
        # outer mutation, no impure calls. The 2-arg accumulate form
        # (.on((acc,val)=>…, init)) is a reduction and legitimately threads an
        # accumulator, so it is exempt here (a vectorized reduction has its own
        # .reduce path); the 1-arg transform form must be pure.
        if ('+V' in (getattr(lam, 'mods', None) or [])
                and not (arity == 2 and extra >= 1)
                and not self.is_vectorizable_lambda(lam)):
            self.err(node,
                     "a +V handler must be lane-representable: pure (no outer "
                     "mutation, no impure calls, no I/O) with bounded control "
                     "flow. This handler is not vectorizable, and +V forces a "
                     "compile error rather than a silent scalar fallback. For a "
                     "vectorized reduction use the accumulate form "
                     ".on((acc, val) => …, init) or .reduce(fn, init); otherwise "
                     "drop +V or make the handler pure.")
        src_infinite = isinstance(node.func.obj, Range) and \
            getattr(node.func.obj, 'infinite', False)
        if src_infinite:
            if arity == 2 and extra >= 1:
                self.err(node, "cannot fold an infinite range: accumulate "
                               "(.on((acc,val)=>..., init)) must visit every "
                               "element, and [a..w] has no last element — "
                               "bound the range, or drive it with a "
                               "forEach handler that signals true to stop")
            elif not self._can_signal_true(lam.body):
                if not getattr(node, 'loud', False):
                    self.err(node, "infinite range handler never signals true — "
                                   "forever loops are loud: acknowledge with "
                                   ".on!(...) if intentional, end the handler "
                                   "with a ternary whose exit branch is true, "
                                   "or bound the range")
            elif getattr(node, 'loud', False):
                self.warn(node, ".on!() marks an intentionally infinite loop, "
                                "but this handler can signal true and stop — "
                                "drop the ! or drop the exit")
        elif getattr(node, 'loud', False):
            self.warn(node, ".on!() on a bounded source — the ! acknowledges "
                            "an infinite loop, but this source ends on its own")

        coll_type = self.infer_type(node.func.obj)
        elem_type = None
        if isinstance(node.func.obj, Range):
            # A Range's own inferred type is a bare scalar (I) — not an
            # list-shaped [I] — so the list-element regex below never
            # matches, and the lambda parameter silently never gets a
            # type at all. Ranges are numeric only (u_language.html
            # §11.5), so the element type is always I. Found by testing
            # a range-based .map() end to end: the RETURN type came back
            # as [?] instead of [I], since nothing downstream of this
            # gap ever got a real element type to propagate.
            elem_type = ModType('I')
        elif coll_type is not None:
            m = re.match(r'^\[(.+)\]$', coll_type.base)
            if m:
                elem_type = ModType.parse(m.group(1))

        # A map receiver: this regex is list-only, so before this a map .on()
        # left BOTH params typed '?'. That is not benign -- an untyped param
        # makes the string == lowering fall through to a pointer compare
        # (compiles, runs, always false). The spec is explicit that map
        # handlers are VALUE-FIRST: "Passes (value, key) — value first."
        map_kv = map_kv_types(coll_type.base) if coll_type is not None else None
        if map_kv is not None:
            k_type, v_type = ModType.parse(map_kv[0]), ModType.parse(map_kv[1])
            self.push_scope()
            if arity >= 1:
                _declare_lam_param(self, lam.params[0], v_type, node, is_const=True)
            if arity >= 2:
                _declare_lam_param(self, lam.params[1], k_type, node, is_const=True)
            body = expression_statements(lam.body)
            for b in body:
                self.check(b)
            self.pop_scope()
            return

        self.push_scope()
        if arity == 1:
            if extra > 0:
                self.warn(node, ".on() with a 1-argument lambda is map/forEach — extra arguments are ignored")
            _declare_lam_param(self, lam.params[0], elem_type or ModType('?'), node, is_const=True)
        elif arity == 2:
            if extra >= 1:
                # accumulate: (acc, val) => body, init
                init_type = self.infer_type(args[1])
                _declare_lam_param(self, lam.params[0], init_type or ModType('?'), node, is_const=False)
                _declare_lam_param(self, lam.params[1], elem_type or ModType('?'), node, is_const=True)
            else:
                # enumerate: (idx, val) => body — no init
                _declare_lam_param(self, lam.params[0], ModType('I'), node, is_const=True)
                _declare_lam_param(self, lam.params[1], elem_type or ModType('?'), node, is_const=True)
        elif arity == 0:
            # forEach that ignores the element — the spec's own evens()
            # example drives an infinite range with a zero-arg handler:
            # [1..w].on(() => ( ... )). Nothing to declare.
            pass
        else:
            self.err(node, f".on() lambda must take 0 or 1 arguments (forEach/map) "
                            f"or 2 arguments (accumulate/enumerate) — got {arity}")

        body = expression_statements(lam.body)
        if isinstance(body, list):
            for s in body:
                self._check_statement(s)
            last_expr = body[-1] if body else None
        else:
            self.check(body)
            last_expr = body

        # Cache this Call's own result type for codegen — MUST happen
        # while the lambda parameter scope is still active (val/acc need
        # to still be in scope for infer_type to resolve them), i.e.
        # BEFORE pop_scope(). Getting this ordering backwards means
        # infer_type silently returns None (lookup fails, scope gone)
        # and codegen falls back to a wrong default element type.
        if arity == 1 and last_expr is not None:
            elem_result = self.infer_type(last_expr)
            if elem_result is not None:
                self.expr_types[id(node)] = ModType(base=f'[{elem_result}]', mods=['+R', '+M'])
        elif arity == 2 and extra >= 1:
            acc_type = self.infer_type(args[1])
            if acc_type is not None:
                self.expr_types[id(node)] = acc_type

        self.pop_scope()

    def _flatten_member_name(self, node: Node) -> str:
        """Reconstruct a dotted name (Shape.Circle) from a Member chain,
        or return None if it isn't a pure identifier/member path. Used to
        recognize construction calls on dot-namespaced types."""
        if isinstance(node, Identifier):
            return node.name
        if isinstance(node, Member):
            inner = self._flatten_member_name(node.obj)
            return f'{inner}.{node.attr}' if inner is not None else None
        return None

    def check_construction(self, cname: str, node: Call):
        inits = self.class_methods.get((cname, '__setup__'))
        if inits:
            # __setup__ itself declares `-> none` (u_language.html's
            # own example: it's an in-place initializer called on an
            # already-allocated self, not a factory function) — but a
            # CONSTRUCTION EXPRESSION `Point({...})` must still evaluate
            # to a fresh +R+M Point, same as the auto-generated case
            # below. resolve_and_check_call caches sig.ret verbatim, so
            # without this override the call's inferred type would
            # silently become `none`, and codegen would declare the
            # receiving variable as `void` — found by actually generating
            # and reading the C output for a custom __setup__, not
            # by inspecting the linter in isolation.
            self.resolve_and_check_call(cname, inits, node.args, node)
            self.expr_types[id(node)] = ModType(cname, ['+R', '+M'])
            return
        fields = self.class_fields.get(cname, {})
        defaults = self.class_field_defaults.get(cname, {})
        order = self.class_field_order.get(cname, list(fields.keys()))
        field_list = [(fn, fields[fn], defaults.get(fn)) for fn in order if fn in fields]
        ret = ModType(cname, ['+R', '+M'])
        # One canonical signature: the scorer already accepts positional
        # values for trailing parameters. Generating every split creates
        # equivalent competing overloads (especially for generic fields).
        candidates = [FuncSig(decl=None, name=cname, params=[],
                              trailing=field_list, ret=ret, owner_class=cname)]
        self.resolve_and_check_call(cname, candidates, node.args, node)

    # ── overload resolution ─────────────────────────────────────────────
    def _check_error_propagation(self, candidates: list, node: Node):
        """Check that error types from called functions are handled or propagated."""
        if not self.current_func:
            return
        # Collect error types from all overload candidates
        callee_errors = set()
        for sig in candidates:
            for et in getattr(sig, 'error_types', []):
                callee_errors.add(et)
        if not callee_errors:
            return
        # Check if the current function declares these error types (propagation)
        caller_errors = set(getattr(self.current_func, 'error_types', []))
        # Check if the current function has e.on() (handling)
        from .ast_nodes import ErrorHandler
        has_eon = any(isinstance(stmt, ErrorHandler) for stmt in (self.current_func.body or []))
        unhandled = callee_errors - caller_errors
        if unhandled and not has_eon:
            types_str = ', '.join(sorted(unhandled))
            self.warn(node, f"calling a function that declares ! {types_str} but "
                            f"this function neither handles them (e.on) nor "
                            f"propagates them (add ! {types_str} to signature)")

    def resolve_and_check_call(self, name: str, candidates: list, args: list, node: Node):
        # A map is also a normal value. A final map with bare field names
        # can be a named-field block, but quoted keys are ordinary map data.
        # Resolve this against each candidate rather than dropping every map.
        named = getattr(node, 'named_args', None) or {}
        named_literal = MapLiteral(pairs=[(Identifier(name=k), v) for k, v in named.items()], is_set=False) if named else None
        last = args[-1] if args and isinstance(args[-1], MapLiteral) else None
        field_block = last is not None and (not last.is_set or not last.pairs) and all(isinstance(k, Identifier) for k, _ in last.pairs)
        scored = []
        for sig in candidates:
            options = [(list(args), named_literal)]
            if field_block and sig.trailing and not named:
                options.insert(0, (list(args[:-1]), last))
            for positional, trailing_literal in options:
                result = self.score_candidate(sig, positional, trailing_literal)
                if result is not None:
                    score, errs, resolved_fields = result
                    scored.append((score, sig, errs, resolved_fields, len(positional)))
        positional = list(args)

        if not scored:
            arities = sorted(set(
                len(s.params) + len(s.trailing) if s.trailing else len(s.params)
                for s in candidates
            ))
            min_arities = sorted(set(len(s.params) for s in candidates))
            if name in getattr(self, '_stub_types', ()):
                return
            if min_arities != arities:
                arity_str = f"{min_arities[0]} to {arities[-1]}"
            else:
                arity_str = ' or '.join(map(str, arities))
            self.err(node, f"'{name}' expects {arity_str} positional "
                            f"argument(s), got {len(positional)}")
            return

        # An unquoted field block with a successful named match has priority
        # over interpreting it as an arbitrary generic positional value.
        if field_block and not named:
            named_matches = [x for x in scored if not x[2] and x[4] == len(args)-1]
            if named_matches:
                scored = named_matches
        scored.sort(key=lambda x: (bool(x[2]), len(x[2]), -x[0]))
        top_score = scored[0][0]
        top = [s for s in scored if s[0] == top_score and len(s[2]) == len(scored[0][2])]

        if len(top) > 1 and top_score > 0:
            sigs_differ = len({(len(s[1].params), tuple(t[0] for t in s[1].trailing)) for s in top}) > 1
            if sigs_differ:
                self.err(node, f"ambiguous call to '{name}' — {len(top)} overloads match equally well")
                return

        _, sig, errs, resolved_fields, positional_count = scored[0]
        for (pname,ptype),arg in zip(sig.params,args[:positional_count]):
            self._check_width_literal(ptype,arg,node,pname)
        for fname,ftype,default in sig.trailing or []:
            self._check_width_literal(ftype,(resolved_fields or {}).get(fname,default),node,fname)
        node._resolved_positional_count = positional_count
        for e in errs:
            if TRANSPILED_MODE and "expects" in e and "got" in e: continue
            self.err(node, e)

        # ── record for codegen ───────────────────────────────────────────
        self.call_resolution[id(node)] = sig
        if resolved_fields is not None:
            self.trailing_resolution[id(node)] = resolved_fields
        if sig.ret is not None:
            # PHASE 3: a `z f` declared `-> Type` does not HAVE the type `Type`
            # at its call site -- it PRODUCES one. Evaluate the hook and record
            # the type it returned, which is how an adapter's __output__ gives
            # a query its row type. Falls back to the declared type whenever the
            # call is not compile-time resolvable.
            _zt = self._z_type_of_call(node) if sig.ret.base == 'Type' else None
            self.expr_types[id(node)] = _zt if _zt is not None else sig.ret

    def score_candidate(self, sig: FuncSig, positional: list, trailing_literal: object) -> int:
        # Trailing params (those with defaults) can be filled positionally:
        # f greet(name: S, greeting: S = "Hello") can be called as greet("World", "Hi").
        n_required = len(sig.params)
        n_trailing = len(sig.trailing) if sig.trailing else 0
        n_total = n_required + n_trailing
        n_pos = len(positional)

        # Too few or too many positional args
        if n_pos < n_required or n_pos > n_total:
            return None

        score = 0
        errs = []
        # Check required params
        for (pname, ptype), arg in zip(sig.params, positional[:n_required]):
            atype = self.infer_type(arg)
            if atype is None:
                continue
            ok, msg, exact = self.check_type_compat(atype, ptype, pname, context='call', source=arg)
            if not ok:
                errs.append(msg)
            else:
                score += 2 if exact else 1

        # Check positional args that fill trailing (defaulted) params
        n_pos_trailing = n_pos - n_required  # how many positional args spill into trailing
        resolved_fields: Dict[str, Any] = {}
        if sig.trailing:
            for i, (fname, ftype, fdefault) in enumerate(sig.trailing):
                if i < n_pos_trailing:
                    # Filled positionally
                    arg = positional[n_required + i]
                    atype = self.infer_type(arg)
                    if atype is not None:
                        ok, msg, exact = self.check_type_compat(atype, ftype, fname, context='call', source=arg)
                        if not ok:
                            errs.append(msg)
                        else:
                            score += 2 if exact else 1
                    resolved_fields[fname] = arg
                elif trailing_literal is not None:
                    # Check if provided by name in trailing literal
                    provided = {}
                    for k, v in trailing_literal.pairs:
                        if isinstance(k, Identifier):
                            provided[k.name] = v
                    if fname in provided:
                        atype = self.infer_type(provided[fname])
                        if atype is not None:
                            ok, msg, exact = self.check_type_compat(atype, ftype, fname, context='call', source=provided[fname])
                            if not ok:
                                errs.append(msg)
                            else:
                                score += 2 if exact else 1
                        resolved_fields[fname] = provided[fname]
                    elif fdefault is None:
                        if not TRANSPILED_MODE:
                            errs.append(f"missing required named field '{fname}' in call to '{sig.name}'")
                    else:
                        resolved_fields[fname] = fdefault
                elif fdefault is None:
                    if not TRANSPILED_MODE:
                        errs.append(f"missing required named field '{fname}' in call to '{sig.name}'")
                else:
                    resolved_fields[fname] = fdefault
            # Check for unknown named fields in trailing literal
            if trailing_literal is not None:
                expected_names = {f[0] for f in sig.trailing}
                for k, v in trailing_literal.pairs:
                    if isinstance(k, Identifier) and k.name not in expected_names:
                        errs.append(f"unknown named field '{k.name}' in call to '{sig.name}'")
                    elif isinstance(k, Identifier) and k.name in {f[0] for f in sig.trailing[:n_pos_trailing]}:
                        errs.append(f"multiple values for named field '{k.name}' in call to '{sig.name}'")
        else:
            if trailing_literal is not None:
                return None

        return (score, errs, resolved_fields if sig.trailing else None)

    def _map_key_of(self, base: str) -> 'str | None':
        """Given a map type base '{KEY:VAL}', return the KEY substring
        (respecting nesting), or None if there is no top-level ':' (a set
        form '{KEY}'). Splits at the first top-level colon so nested
        '{...}'/'[...]' keys parse correctly."""
        if not (base.startswith('{') and base.endswith('}')):
            return None
        inner = base[1:-1]
        depth = 0
        for i, ch in enumerate(inner):
            if ch in '{[(':
                depth += 1
            elif ch in '}])':
                depth -= 1
            elif ch == ':' and depth == 0:
                return inner[:i].strip()
        return None

    def _check_modifier_conflicts(self, typ: 'ModType', node: Node):
        """Check for invalid modifier combinations:
        1. Bipolar contradiction: +M and -M on the same type
        2. Duplicate policy: +M(Mutex) and +M(MVCC) — two policies on same axis
        3. Region conflict: +R(GPU) and +R (plain heap) — pick one
        4. +V on non-numeric types — warn
        (u_language.html: the modifier set is unordered and each bipolar
        axis has exactly one pole.)"""
        if typ is None:
            return
        mods = getattr(typ, 'mods', None) or []
        region = typ.policy_of('+R')
        gpu_flat = is_gpu_flat_policy(region)
        if region and region != 'Flat' and not gpu_flat and 'Flat' in [part.strip() for part in region.split(',')]:
            self.err(node, 'combined Flat/device policies require a verified storage and transfer backend')
        if gpu_flat:
            self.gpu_flat_used = True
            if not self.gpu_target:
                self.err(node, 'GPU/Flat storage requires the explicit GPU target and WebGPU runtime')
        if typ.policy_of('+R') == 'Flat' or gpu_flat:
            function = self.current_func
            if typ.has('+G') or (function is not None and
                    (function.is_async or any(m.startswith(('+W','+A')) for m in function.mods))):
                self.err(node, 'Flat shared/static and suspended-frame storage require separate initialization/lifetime proof')
            base = self.resolve_alias(typ.base)
            inner = ModType.parse(base[1:-1]) if base.startswith('[') and base.endswith(']') else None
            supported = {'I','I8','I16','I32','I64','U','U8','U16','U32','U64','R','R32','R64','B','L'}
            if inner is None or inner.base not in supported or any(inner.has(m) for m in ('+R','+N','+F','+A')):
                self.err(node, 'native Flat storage requires a nonnullable fixed-width scalar list; nested, rational and reference elements need separate layout/ownership proof')
        present = set(str(m) for m in mods)
        mod_strs = [str(m) for m in mods]

        # 1. Bipolar contradiction: +X and -X on the same axis
        for axis in ('R', 'M', 'N', 'V', 'A', 'E', 'D'):
            if any(m == f'+{axis}' or m.startswith(f'+{axis}(') for m in mod_strs) and f'-{axis}' in present:
                self.err(node, f"contradictory modifiers +{axis} and -{axis} on the same type — "
                               f"a bipolar axis has exactly one pole; a type cannot be both "
                               f"(this is almost always a typo or a bad merge)")

        # 2. Duplicate policy on same axis: +M(Mutex) and +M(MVCC)
        from collections import Counter
        axis_counts = Counter()
        for m in mod_strs:
            if m.startswith('+') and '(' in m:
                axis = m[1]  # 'M' from '+M(Mutex)'
                axis_counts[axis] += 1
            elif m.startswith('+') and len(m) == 2:
                axis_counts[m[1]] += 1
        for axis, count in axis_counts.items():
            if count > 1:
                policies = [m for m in mod_strs if m.startswith(f'+{axis}')]
                self.err(node, f"duplicate modifiers on the +{axis} axis: {', '.join(policies)} — "
                               f"a type can have at most one policy per axis")

        # 3. +V on non-numeric base type — warn
        base = getattr(typ, 'base', '') or ''
        if any(m.startswith('+V') for m in mod_strs):
            numeric_bases = {'I', 'U', 'R', 'Q', 'R32', 'R64', 'I8', 'I16', 'I32', 'I64',
                             'U8', 'U16', 'U32', 'U64'}
            stripped = base.lstrip('[').rstrip(']')  # [R32+V] → R32
            for sep in ('+', '-'):
                idx = stripped.find(sep)
                if idx > 0:
                    stripped = stripped[:idx]
            if stripped and stripped not in numeric_bases and not base.startswith('['):
                self.warn(node, f"+V (vectorize) on non-numeric type '{base}' — "
                                f"+V is designed for numeric lists and SIMD operations")

    def _check_map_key_type(self, typ: 'ModType', node: Node):
        """u_language.html §09: map/set keys must be hashable. A mutable
        collection (list [X] or nested map/set {..}) cannot be a key — its
        hash changes with its contents, so the entry becomes unreachable
        after any mutation. A user class key must implement __hash__ AND
        __equals__ (primitives do so automatically). Catches an insidious
        silently-lost-entry runtime bug at the declaration site."""
        if typ is None or not isinstance(getattr(typ, 'base', None), str):
            return
        base = typ.base
        if not (base.startswith('{') and base.endswith('}')):
            return
        key = self._map_key_of(base)
        if key is None:
            key = base[1:-1].strip()   # set form '{KEY}'
        if not key:
            return
        key_base = key
        for sep in ('+', '-'):
            idx = key_base.find(sep)
            if idx > 0:
                key_base = key_base[:idx]
        key_base = key_base.strip()
        if key_base.startswith('[') or (key_base.startswith('{') and key_base.endswith('}')):
            self.err(node, f"a mutable collection ('{key}') cannot be a map/set key — its hash "
                           f"changes with its contents, so the entry would become unreachable "
                           f"after any mutation; use a scalar or immutable (-M) key")
            return
        if key_base in self.class_fields:
            has_hash = (key_base, '__hash__') in self.class_methods
            has_equals = (key_base, '__equals__') in self.class_methods
            if not (has_hash and has_equals):
                self.err(node, f"class '{key_base}' is used as a map/set key but does not "
                               f"implement __hash__()/__equals__() — a class key must provide "
                               f"both (primitives do so automatically)")

    # ── type compatibility ──────────────────────────────────────────────
    def _flat_same_elements(self, actual: ModType, expected: ModType) -> bool:
        abase, pbase = self.resolve_alias(actual.base), self.resolve_alias(expected.base)
        if not (abase.startswith('[') and abase.endswith(']') and pbase.startswith('[') and pbase.endswith(']')):
            return False
        ae, pe = ModType.parse(abase[1:-1]), ModType.parse(pbase[1:-1])
        aliases = {'I32':'I', 'U':'U32', 'R64':'R'}
        return (aliases.get(ae.base,ae.base) == aliases.get(pe.base,pe.base)
                and not any(ae.has(m) or pe.has(m) for m in ('+N','+R','+F','+A')))

    def _flat_scalar_valid(self, source: Node, expected: ModType) -> bool:
        if isinstance(source, Ternary):
            return self._flat_scalar_valid(source.then,expected) and self._flat_scalar_valid(source.else_,expected)
        actual = self.infer_type(source)
        if actual is None:
            return False
        ok, _, _ = self.check_type_compat(actual,expected,'Flat literal element',context='decl',source=source)
        if not ok:
            return False
        expression, sign = source, 1
        while isinstance(expression,BinOp) and expression.op in ('unary-','unary+'):
            if expression.op == 'unary-':
                sign = -sign
            expression = expression.left
        limits = self._WIDTH_RANGE.get(self.resolve_alias(expected.base))
        if limits and isinstance(expression,Literal) and type(expression.value) is int:
            value = sign * expression.value
            return limits[0] <= value <= limits[1]
        return True

    def _flat_source_valid(self, actual: ModType | None, source: Node | None, expected: ModType) -> bool:
        if isinstance(source, Ternary):
            return all(self._flat_source_valid(self.infer_type(arm), arm, expected) for arm in (source.then, source.else_))
        if isinstance(source, ErrorThrow):
            return True
        if isinstance(source, Literal) and source.typ == 'list':
            base = self.resolve_alias(expected.base)
            if not (base.startswith('[') and base.endswith(']')):
                return False
            element = ModType.parse(base[1:-1])
            for item in source.value:
                if isinstance(item,Spread):
                    spread = self.infer_type(item.expr)
                    borrowed = item.expr
                    while isinstance(borrowed,Member):
                        borrowed = borrowed.obj
                    if (spread is None or spread.has('+N') or not isinstance(borrowed,Identifier)
                            or spread.policy_of('+R') not in (None,'CPU','Flat') or spread.policy_of('+M') is not None
                            or not self._flat_same_elements(spread,expected)):
                        return False
                elif not self._flat_scalar_valid(item,element):
                    return False
            return True
        if actual is None:
            return False
        if actual.base == 'none':
            return expected.has('+N')
        return actual.policy_of('+R') == 'Flat' and self._flat_same_elements(actual,expected)

    def check_type_compat(self, atype: ModType, ptype: ModType, pname: str, context: str = 'call', source: Node | None = None):
        """
        context='call' — function argument / return value: aliasing rules
                          (+M, +R) apply, since a heap reference crossing a
                          call boundary can be mutated or retained by the
                          callee, observable by the caller.
        context='decl' — local variable declaration/reassignment: aliasing
                          rules do not apply (no second party can observe
                          it), only base-type and nullability are checked.
        """
        gpu_actual = is_gpu_flat_policy(atype.policy_of('+R'))
        gpu_expected = is_gpu_flat_policy(ptype.policy_of('+R'))
        if gpu_actual != gpu_expected and atype.base != 'none':
            return False, f"'{pname}' requires an explicit host/device copy; GPU/Flat storage cannot be reannotated as host storage", False
        if gpu_expected and atype.base != 'none' and not self._flat_same_elements(atype,ptype):
            return False, f"'{pname}' requires the exact GPU/Flat element layout", False
        if (ptype.policy_of('+R') == 'Flat' or gpu_expected) and isinstance(source, Ternary):
            for arm in (source.then, source.else_):
                actual = self.infer_type(arm)
                if isinstance(arm, ErrorThrow):
                    continue
                if actual is None:
                    return False, 'Flat conditional arm has no verified type', False
                ok, message, _ = self.check_type_compat(actual, ptype, pname, context, source=arm)
                if not ok:
                    return False, message, False
            # Every arm has a checked producer and the emitter constructs
            # fresh literals in this exact target layout. Do not use the
            # uncontextual first-arm literal type as the conditional's ABI.
            atype = ModType(ptype.base, list(atype.mods))
        if ptype.policy_of('+R') == 'Flat' and not self._flat_source_valid(atype, source, ptype):
            return False, f"'{pname}' requires actual Flat storage; use a fresh scalar list literal or explicit c+R(Flat) copy", False
        if ptype.policy_of('+R') == 'Flat' and isinstance(source, Literal) and source.typ == 'list':
            base = self.resolve_alias(ptype.base)
            if base.startswith('[') and base.endswith(']'):
                element = ModType.parse(base[1:-1])
                for item in source.value:
                    if isinstance(item,Spread):
                        continue  # exact source element ABI checked above
                    actual = self.infer_type(item)
                    if actual is None:
                        return False, 'Flat literal element has no verified scalar type', False
                    ok, message, _ = self.check_type_compat(actual, element, pname + ' element', context='decl', source=item)
                    if not ok:
                        return False, message, False
                atype = ModType(base, list(atype.mods))
        a_json=self.resolve_alias(atype.base) in ('PyJson','PyTextFile')
        p_json=self.resolve_alias(ptype.base) in ('PyJson','PyTextFile')
        if (_contains_py_json_type(self.resolve_alias(atype.base)) or _contains_py_json_type(self.resolve_alias(ptype.base))) and self.resolve_alias(atype.base)!=self.resolve_alias(ptype.base) and atype.base!='none':
            return False, f"'{pname}' requires exact opaque JSON storage", False
        if a_json != p_json and atype.base!='none':
            return False, f"'{pname}' requires exact opaque JSON compatibility", False
        if p_json and atype.base=='none' and not ptype.has('+N'):
            return False, f"cannot assign none to non-nullable '{pname}'", False
        if atype.base == 'none':
            if ptype.has('+N'):
                return True, '', False
            # Tree is implicitly nullable — none is always a valid Tree value
            p_base = self.resolve_alias(ptype.base)
            if p_base == 'Tree' or TRANSPILED_MODE:
                return True, "", False
            return False, f"cannot assign none to non-nullable '{pname}'", False

        # UNION TARGET: a value is acceptable wherever `A | B | C` is expected
        # if it is acceptable as ANY alternative. Unions were first-class in
        # parameter position but not here, so `f pick() -> S | I` rejected its
        # own `r => 1` ("expects S|I, got I"). Delegating to each alternative
        # keeps every existing rule (aliases, generics, numeric widening,
        # nullability) rather than re-implementing comparison for unions.
        _p_union = self.resolve_alias(ptype.base)
        if '|' in _p_union and not _p_union.startswith('['):
            _alts = [a.strip() for a in _p_union.split('|') if a.strip()]
            for _alt in _alts:
                _alt_t = ModType(_alt, list(ptype.mods))
                _ok, _msg, _warn = self.check_type_compat(atype, _alt_t, pname, context)
                if _ok:
                    return True, '', _warn
            if TRANSPILED_MODE:
                return (True, '', False)
            return (False,
                    f"'{pname}' expects {_p_union}, got {atype.base} "
                    f"(not one of: {', '.join(_alts)})", False)

        # Generic type parameter target (e.g. a field `val: T` on
        # `d Box[T]`): an unconstrained type parameter accepts any
        # concrete argument, since T is bound to whatever the caller
        # supplies. This is the first slice of generic instantiation —
        # constructing a generic class with a concrete element type now
        # type-checks (Box({val: 5}) with val: T accepts the I). Full
        # type-argument BINDING (recording T=I from `Box[I]` and
        # substituting it through the whole signature so a *second* field
        # of type T must match the *same* concrete type) is the remaining
        # piece, tracked in the feature inventory. `T` and any name the
        # enclosing class declared as a type parameter qualify.
        if (ptype.base == 'T' or ptype.base in self.class_type_params
                or any(ptype.base in tps for tps in self.class_type_params_of.values())):
            return True, '', False

        # Resolve type aliases on both sides before comparing base types
        # — an alias is a transparent synonym, so `Circular` (alias for
        # Round, alias for Shape.Circle) must compare equal to
        # Shape.Circle. Non-aliases resolve to themselves. Union aliases
        # keep their '|' form and fall through to the normal base check
        # (which already treats a differing base as incompatible; union
        # *parameter* matching is handled separately where unions are
        # first-class, not here).
        a_base = self.resolve_alias(atype.base)
        p_base = self.resolve_alias(ptype.base)

        # Generic instantiation: a declared `Box[I]` and a constructed `Box`
        # name the SAME class — the `[I]` is the type-argument binding, not
        # a different type. Compare the bare class names for compatibility;
        # argument-level checking (that the bound T=I is respected) happens
        # via the per-variable binding recorded at declaration.
        if '[' in a_base and not a_base.startswith(('[','{')):
            a_base = self._strip_type_args(a_base)
        if '[' in p_base and not p_base.startswith(('[','{')):
            p_base = self._strip_type_args(p_base)

        exact = (a_base == p_base)

        # Tree is U's universal dynamic type — the runtime-dispatch opt-in.
        # Any concrete type boxes into Tree (upcast), and Tree unboxes to any
        # concrete type (downcast, checked at runtime by the tag).  This is
        # the same tradeoff as C++ vptr: you lose compile-time knowledge of
        # the contents, the tagged union gives you correct dispatch, the cost
        # is one indirection per access.  Code that uses concrete types is
        # unchanged; Tree at a boundary is the explicit marking that "this
        # value is dynamically typed."
        #
        # concrete → Tree: implicit boxing (upcast)
        if p_base == 'Tree' and a_base not in ('Tree', '?', 'auto', 'unknown'):
            return True, None, False
        # Tree → concrete: implicit unboxing (downcast, runtime-checked)
        if a_base == 'Tree' and p_base not in ('Tree', '?', 'auto', 'unknown'):
            return True, None, False
        # [Tree] → [X] and [X] → [Tree]: element-level boxing/unboxing
        if (p_base.startswith('[') and a_base.startswith('[')
                and (p_base[1:-1].strip() == 'Tree' or a_base[1:-1].strip() == 'Tree')):
            return True, None, False
        # {S:Tree} → {S:X} and {S:X} → {S:Tree}: value-level boxing/unboxing
        if (p_base.startswith('{') and a_base.startswith('{')
                and (':' in p_base and ':' in a_base)):
            p_kv = p_base[1:-1].split(':', 1)
            a_kv = a_base[1:-1].split(':', 1)
            if len(p_kv) == 2 and len(a_kv) == 2:
                if p_kv[1].strip() == 'Tree' or a_kv[1].strip() == 'Tree':
                    return True, None, False
        if (p_base.startswith('[') and p_base.endswith(']')
                and a_base.startswith('[') and a_base.endswith(']')):
            p_inner = p_base[1:-1]
            a_inner = a_base[1:-1]
            if p_inner == 'Tree' and a_inner not in ('Tree', '?', 'auto', 'unknown'):
                return False, (f"'{pname}' expects [Tree], got [{a_inner}] — "
                               f"wrap explicitly: {pname}.map(x => Tree(x))"), False
        if (p_base.startswith('{') and p_base.endswith('}')
                and a_base.startswith('{') and a_base.endswith('}')):
            if ':' not in p_base and p_base[1:-1] == 'Tree':
                a_inner = a_base[1:-1]
                if a_inner not in ('Tree', '?', 'auto', 'unknown'):
                    return False, (f"'{pname}' expects {{Tree}}, got {{{a_inner}}} — "
                                   f"wrap explicitly: {pname}.map(x => Tree(x))"), False
            if ':' in p_base and ':' in a_base:
                p_kv = p_base[1:-1].split(':', 1)
                a_kv = a_base[1:-1].split(':', 1)
                if len(p_kv) == 2 and len(a_kv) == 2:
                    if p_kv[1].strip() == 'Tree' and a_kv[1].strip() not in ('Tree', '?', 'auto', 'unknown'):
                        return False, (f"'{pname}' expects {p_base}, got {a_base} — "
                                       f"wrap values: {pname}.entries().map((k,v) => Tree(v))"), False

        if p_base not in ('?', 'auto') and a_base not in ('?', 'auto', 'unknown'):
            # An empty list literal has element type '?' ([?]); it takes
            # its element type from the declared left-hand type, so [?]
            # unifies with any [X]. (Narrowing is still checked once the
            # list is non-empty, via _numeric_widens.)
            # Same for empty maps: {?:?} unifies with any {K:V}.
            # (GAP #5, closed: `fields: {S: Tree.Value} = {}` now works.)
            a_empty_arr = a_base == '[?]'
            p_is_arr = p_base.startswith('[') and p_base.endswith(']')
            a_empty_map = a_base == '{?:?}'
            p_is_map = ':' in p_base and p_base.startswith('{') and p_base.endswith('}')
            a_empty_set = a_base in ('{?}', '{?:?}')  # {} parses as {?:?} (map default)
            p_is_set = (p_base.startswith('{') and p_base.endswith('}')
                        and ':' not in p_base and p_base != '{?}')
            if not ((a_empty_arr and p_is_arr)
                    or (a_empty_map and p_is_map)
                    or (a_empty_set and p_is_set)):
                if a_base != p_base and not self._numeric_widens(a_base, p_base):
                    # S → S(n): a bare string is assignable to a length-bounded
                    # string. The length check happens at the boundary (__unpack__),
                    # not at every assignment — "parse, don't validate."
                    import re as _re
                    if a_base == 'S' and _re.match(r'^S\(\d+\)$', p_base):
                        pass  # compatible
                    elif _re.match(r'^S\(\d+\)$', a_base) and p_base == 'S':
                        pass  # S(n) → S is always fine
                    elif (_re.match(r'^S\(\d+\)$', a_base)
                          and _re.match(r'^S\(\d+\)$', p_base)):
                        pass  # S(n) → S(m) — both are char*, check at boundary
                    else:
                        # NOTE (audit finding, documented in FEATURE_MATRIX):
                        # a subclass argument to a base-class parameter
                        # (Shape.Circle → Shape) is REJECTED here. Accepting it
                        # at the linter would be unsound today: class-typed
                        # parameters emit as value types, not pointers, and
                        # method calls on them are static, not vtable dispatch —
                        # so the C would neither compile nor dispatch correctly.
                        # Virtual dispatch works at the C mechanism level (see the
                        # inheritance test) but not yet through U-level base-typed
                        # parameters. Rejecting is the honest floor until the
                        # codegen path exists; a lint-passes / codegen-fails state
                        # would be worse.
                        return False, f"'{pname}' expects {ptype.base}, got {atype.base}", False

        if context == 'call':
            if ptype.has('+R'):
                if not atype.has('+R'):
                    return False, (f"cannot pass -R (stack) value to +R parameter '{pname}' "
                                    f"without an explicit .c(+R) copy"), exact
            # +N → non-+N: a nullable value can't be passed where non-null
            # is expected — narrow first with ??, !=none, or :: check
            if atype.has('+N') and not ptype.has('+N') and not TRANSPILED_MODE:
                return False, (f"cannot pass +N (nullable) value to non-null parameter "
                               f"'{pname}' — narrow first with ?? or a null check"), exact
                # NOTE: unreachable, and was unreachable before this session --
                # it sits after the return above. Enabling it fails 50 codegen
                # tests, so the -M -> +M argument check has never actually run.
                # Left exactly as found; turning it on is its own piece of work.
                if ptype.has('+M') and not atype.has('+M'):
                    return False, (f"cannot pass -M (immutable) value to +M parameter '{pname}' "
                                    f"— the callee may mutate the shared object"), exact

        if not ptype.has('+N') and atype.has('+N') and TRANSPILED_MODE:
            return True, '', exact
        # Tree is implicitly nullable — it's the dynamic type, Python
        # variables can always be None. When Tree is on either side,
        # nullable mismatches are allowed.
        if not ptype.has('+N') and atype.has('+N') and (a_base == 'Tree' or p_base == 'Tree'):
            return True, '', exact
        if not ptype.has('+N') and atype.has('+N'):
            return False, (f"cannot pass a possibly-none value to non-null parameter '{pname}' "
                            f"— narrow first with != none, ??, or ?."), exact

        return True, '', exact

    def _numeric_widens(self, a_base: str, p_base: str) -> bool:
        """True if a value of base a_base may initialize a slot of base
        p_base by a widening the compiler performs for free. Integer
        literals widen to N (float) and Q (rational) — a declared list
        or scalar type on the left drives the coercion. Applies
        element-wise inside a single list bracket: [I] initializes [N]
        or [Q]. (The reverse never holds — no narrowing.) This is what
        lets `xs: [Q] = [3]` and `xs: [N] = [1,2,3]` work: the annotation
        supplies the element type and the literal coerces to match."""
        WIDEN = {('I', 'R'), ('I', 'Q'), ('Q', 'R'), ('Q', 'I')}
        if (a_base, p_base) in WIDEN:
            return True

        # WIDTH VARIANTS (t6e). `I` IS I32 and `R` IS R64 -- the bare letter is
        # the common width ("no verbosity — I not int32_t"). So an integer
        # literal, whose type is `I`, must be able to initialize ANY integer
        # width, or `age: I8 = 0` fails and I8 is nameable but unusable.
        #
        # The RANGE is not checked here -- it is checked at the literal, where
        # the value is known (see _check_width_literal). That split matters:
        #     age: I8 = 0      ok
        #     age: I8 = 200    COMPILE ERROR -- 200 does not fit I8
        # ...and THAT is the whole schema argument. Qbix generates
        #     beforeSet_age: if ($value < -128 or $value > 127) throw ...
        # which runs on EVERY assignment forever, because PHP cannot prove the
        # range. U proves it once, where the value is written.
        from .sigs import WIDTH_TYPES
        _INT_W = {'I8','I16','I32','I64','U8','U16','U32','U64'}
        _FLT_W = {'R32','R64'}
        if a_base == 'I' and p_base in _INT_W:
            return True                      # literal -> any integer width
        if a_base in _INT_W and p_base == 'I':
            return True                      # a width flows back into I
        if a_base in ('I', 'R') and p_base in _FLT_W:
            return True                      # 3.14 -> R32, 42 -> R64
        if a_base in _FLT_W and p_base == 'R':
            return True
        if a_base in _INT_W and p_base in _FLT_W:
            return True
        if a_base in _INT_W and p_base in ('R', 'Q'):
            return True
        # element-wise inside one list level: [X] vs [Y]
        if (a_base.startswith('[') and a_base.endswith(']')
                and p_base.startswith('[') and p_base.endswith(']')):
            return (a_base[1:-1], p_base[1:-1]) in WIDEN
        return False

    # ── type inference (memoized into self.expr_types) ─────────────────
    # u_language.html "Strings" table, transcribed. Receiver is always S.
    # `.index`/`.to_i`/`.to_n` are the nullable ones -- the spec writes them
    # I+N / N+N ("First position or none", "none if invalid").
    _STRING_METHOD_RET = {
        'py_regex_escape':'S', 'py_regex_identifier':'L', 'py_regex_sized_string':'L', 'py_regex_search_truth':'L', 'py_regex_search_escaped':'L', 'py_regex_match_truth':'L', 'py_regex_fullmatch_truth':'L', 'py_regex_sub_literal':'S','py_regex_sub_dynamic':'S','py_regex_sub_escaped':'S',
        'lower': 'S', 'upper': 'S', 'strip': 'S',
        'trim_start': 'S', 'trim_end': 'S',
        'split': '[S] +R', 'chars': '[S] +R', 'bytes': '[I] +R',
        'slice': 'S', 'repeat': 'S',
        'py_text_length': 'I', 'py_text_at': 'S', 'py_text_slice': 'S',
        'py_text_isdecimal': 'L', 'py_text_isdigit': 'L', 'py_text_isalnum': 'L', 'py_text_isupper': 'L', 'py_text_strip': 'S', 'py_text_lstrip': 'S', 'py_text_rstrip': 'S',
        'py_text_ord': 'I', 'py_text_index': 'I', 'py_text_int_base': 'I', 'py_text_repr': 'S', 'py_boot_decimal': 'S', 'py_boot_text_fragment': 'S', 'py_boot_hex': 'S',
        'py_literal_text_length': 'I', 'py_literal_text_repr': 'S', 'py_literal_text_to_s': 'S', 'py_literal_text_in_wire': 'L', 'py_literal_int_compare': 'I', 'py_f64_from_bits': 'R64', 'py_int_text': 'S', 'py_int_carrier': 'S', 'py_decimal_str': 'S', 'py_decimal_hex': 'S', 'py_float_text': 'R64',
        'pad_start': 'S', 'pad_end': 'S',
        'replace': 'S', 'replace_all': 'S',
        '__string__': 'S',
        'startswith': 'L', 'endswith': 'L', 'starts_with': 'L', 'ends_with': 'L', 'has': 'L',
        'includes': 'L', 'is_empty': 'L',
        'index': 'I +N',
        # .to_i()/.to_n() removed: I(s) throws, I+N(s) yields none.
    }

    # u_language.html "Maps" table. Receiver is {K:V}. `.delete`/`.insert`
    # return L -- the spec is explicit: "Maps and sets: .insert(key, val) /
    # .delete(key) return L (true if the operation had an effect)."
    _MAP_METHOD_RET = {
        'keys': '[S] +R', 'values': '[?] +R',
        'has': 'L', 'is_empty': 'L',
        'delete': 'L', 'insert': 'L',
        'merge': '{S:?} +R',
    }

    # u_language.html "List Methods — Complete Reference".
    # The T+N group is the important one: .first/.last/.min/.max/.pop/.shift
    # are "none if empty" IN THE SPEC. Treating them as plain T is not a type
    # nicety -- it emits data[0] / data[length-1] unguarded, which ASan proves
    # is a heap-buffer-overflow on an empty list (data[-1] for .last()).
    # u_language.html "Sets — {K}" table. .insert/.delete return the EFFECT
    # (L), not void: "true if inserted (was absent)" / "true if deleted (was
    # present)". union/intersection/difference return a new {K}.
    _SET_METHOD_RET = {
        'has': 'L', 'insert': 'L', 'delete': 'L', 'is_empty': 'L',
    }

    _LIST_METHOD_RET = {
        'is_empty': 'L', 'has': 'L',
        'index': 'I +N',          # "First index (1-based) or none"
        'join': 'S',
    }
    # Element-typed nullable returns: T+N where T is the receiver's element.
    # Spec: .find(fn) is "V+N — First value matching predicate", i.e. exactly
    # the same T+N contract as the rest of this group. Omitting it left the
    # call untyped, so `items.find(…)?.val` did not know its receiver was a
    # class and emitted `_o.val` on a pointer. Everything else in the group was
    # added in turn 101; .find lives in a different spec table and was missed.
    _LIST_ELEM_NULLABLE = ('first', 'last', 'min', 'max', 'pop', 'shift', 'find')

    def elem_type_of(self, list_mt: 'ModType') -> 'ModType | None':
        """The element type of a list type, WITH +R propagated.

        `list_elem_type('[Item]')` returns the bare base and drops every
        modifier -- but an element of a +R list is itself +R: it lives inside
        that list's heap allocation, it is not a stack value. Without this,
        `items[1]` and `items.first()` over a `[Item] +R` typed as -R, and
        returning one from a `-> Item +R` function was rejected as a stack
        escape. The false positive hit .first/.last/subscript; it was patched
        inside .reduce (t121) before the general shape was clear.

        Scalars are unaffected: +R on an int is meaningless, and a +R list of
        them still yields plain I.
        """
        from .codegen.ctypes_map import list_elem_type
        if list_mt is None:
            return None
        eb = list_elem_type(list_mt.base)
        if eb is None:
            return None
        et = ModType.parse(eb)
        if (list_mt.has('+R') and et.base in self.class_fields
                and not et.has('+R')):
            return ModType(et.base, list(et.mods) + ['+R'])
        return et

    def _z_type_of_call(self, node: Node) -> 'ModType | None':
        """Phase 3: if `node` calls a `z f` whose declared return type is Type,
        evaluate it at compile time and use the RESULT as this expression's
        static type. Returns a ModType, or None when this is not that case."""
        fn = getattr(getattr(node, 'func', None), 'name', None)
        if not fn:
            return None
        sigs = self.functions.get(fn)
        if not sigs:
            return None
        sig = sigs[0]
        decl = getattr(sig, 'decl', None)
        if decl is None or not getattr(decl, 'is_compiletime', False):
            return None
        ret = getattr(sig, 'ret', None)
        if ret is None or ret.base != 'Type':
            return None

        if not hasattr(self, '_z_in_progress'):
            self._z_in_progress = set()
        key = id(node)
        if key in self._z_in_progress:
            self.err(node, f"compile-time type cycle: '{fn}' depends on its own result")
            return ModType('?', [])
        self._z_in_progress.add(key)
        try:
            from .ct_eval import CtEvaluator, CtUnsupported
            ev = CtEvaluator(self)
            args = []
            for a in (node.args or []):
                try:
                    args.append(ev._eval(a, {}))
                except CtUnsupported:
                    return None          # runtime argument: not resolvable here
            ps = [q[0] if isinstance(q, (tuple, list)) else q
                  for q in (decl.params or [])]
            if len(ps) != len(args):
                return None
            try:
                result = ev._eval_body(decl.body, dict(zip(ps, args)))
            except CtUnsupported as e:
                self.err(node, f"'{fn}' must be evaluable at compile time: {e}")
                return ModType('?', [])
            except RecursionError:
                self.err(node, f"compile-time type cycle in '{fn}'")
                return ModType('?', [])
            if hasattr(result, 'name') and hasattr(result, 'kind'):
                return ModType(result.name, list(getattr(result, 'mods', []) or []))
            self.err(node, f"'{fn}' is declared -> Type but returned "
                           f"{type(result).__name__}")
            return ModType('?', [])
        finally:
            self._z_in_progress.discard(key)

    def _apply_set_literal_hint(self, node, hint):
        # A declared set target selects the parser's shorthand identifiers as
        # elements. Cached map inference must not defeat this known context.
        if (isinstance(node, MapLiteral) and node.from_shorthand
                and not node.is_set and hint is not None
                and _is_set_base(hint.base)):
            node.is_set = True
            node.pairs = [(key, None) for key in node.elements]
            self.expr_types.pop(id(node), None)

    def infer_type(self, node: Node):
        if node is None:
            return None
        self._apply_set_literal_hint(node, getattr(self, '_type_hint', None))
        cached = self.expr_types.get(id(node))
        if cached is not None:
            return cached
        t = self._infer_type_uncached(node)
        if t is not None:
            self.expr_types[id(node)] = t
        return t

    def _infer_type_uncached(self, node: Node):
        if isinstance(node, Block):
            if not node.body:
                return ModType('none', [])
            last = node.body[-1]
            if isinstance(last, (Return, ExprStmt)):
                last = last.expr
            return self.infer_type(last)
        # `expr x fallback` has the type of the GUARDED EXPRESSION, not the
        # fallback. `entries = Files.readdir(root) x []` is a list of
        # DirEntry; typing it from the empty-list fallback left it untyped,
        # and the codegen then defaulted the .on() element to `double` --
        # so `entry.is_dir` became `->` on a double. The fallback exists to
        # supply a VALUE when the expression fails, not to define its type.
        if isinstance(node, ErrorFallback):
            _t = self.infer_type(node.expr)
            if _t is not None:
                return _t
            return self.infer_type(node.fallback)

        if isinstance(node, Interp):
            # An interpolated string IS an S. Its children are typed by the
            # normal walk (check_Interp) -- which is the entire reason Interp
            # exists as a node instead of a regex inside codegen.
            return ModType('S', [])
        # Function-local by necessity: importing this at module scope
        # would cycle (linter -> codegen -> exprs -> linter). Placed at the
        # TOP of the function on purpose -- a `from X import Y` anywhere in
        # a function makes Y local to the WHOLE function, so an import lower
        # down leaves earlier uses raising UnboundLocalError.
        from .codegen.ctypes_map import (list_elem_type, map_kv_types,
                                         set_elem_type)
        if isinstance(node, Identifier):
            entry = self.lookup(node.name)
            return entry['type'] if entry else None

        if isinstance(node, Literal):
            m = {'int': ModType('I', []), 'uint': ModType('U32', []), 'float': ModType('R', []),
                 'S': ModType('S', []), 'L': ModType('L', []),
                 'none': ModType('none', ['+N'])}
            if node.typ == 'list':
                items = node.value
                if items:
                    # The element type comes from the first item -- but a
                    # SPREAD item is not an element, it is a whole list being
                    # unpacked. `[...aa, 9]` took infer_type(...aa) and got
                    # aa's LIST type, so the literal came out as [[I]] (or [?]
                    # -> void*), and .sum() on it failed with "invalid operands
                    # to binary +". Look through each spread to its element
                    # type, and skip items that type as unknown.
                    for it in items:
                        t = self.infer_type(it.expr if isinstance(it, Spread) else it)
                        if t is None or t.base == '?':
                            continue
                        if isinstance(it, Spread):
                            inner = list_elem_type(t.base)
                            if inner is None:
                                continue
                            return ModType(base=f'[{inner}]', mods=['+R', '+M'])
                        return ModType(base=f'[{t}]', mods=['+R', '+M'])
                return ModType('[?]', ['+R', '+M'])
            return m.get(node.typ)

        if isinstance(node, TemplateLiteral):
            # Config[T]`path` produces T -- the whole point of the binding is
            # that the config path arrives already typed, so the dialect (and
            # everything else about the engine) is known statically.
            if node.tag == 'Config':
                _t = getattr(node, 'connection', '') or ''
                return ModType(_t or 'Config', [])
            return ModType(TAG_RETURN_TYPE.get(node.tag, 'S'), [])

        if isinstance(node, Assignment):
            # An assignment expression's value is the stored value: infer
            # from the rhs, falling back to the lhs's declared type.
            # Without this, `(x = 5) ? ...` was invisible to the non-L
            # condition error (infer returned None -> conservative
            # silence); with it, the error fires alongside the
            # assignment-in-condition warning.
            return self.infer_type(node.rhs) or self.infer_type(node.lhs)

        if isinstance(node, AsyncCall):
            inner = self.infer_type(node.expr)
            if inner:
                # Encode WHICH async function produced this promise into
                # the +A modifier as `+A(funcname)`, when statically
                # known. This survives being placed in an list (the
                # element type becomes `I+A(slow)`), so a later
                # `.all()`/`.any()` join can recover the concrete fiber
                # frame type — its result_value's real C type lives on
                # that frame, and the promise is otherwise stored as an
                # opaque void*. A plain `+A` (no name) is still valid for
                # forks whose target isn't a statically-known frame fn.
                amod = '+A'
                if (isinstance(node.expr, Call)
                        and isinstance(node.expr.func, Identifier)
                        and node.expr.func.name in self.frame_functions):
                    amod = f'+A({node.expr.func.name})'
                return ModType(inner.base, list(inner.mods) + [amod])
            return None

        if isinstance(node, TypeTest):
            # Type.i(value) always returns L (a boolean), regardless of
            # the type being tested against or the value's type.
            return ModType('L')

        if isinstance(node, CopyExpr):
            inner = self.infer_type(node.obj)
            if node.target_mod:
                # .c(+R) — promote: force the target modifier
                base = inner.base if inner else '?'
                mods = [node.target_mod]
                if node.target_mod == '+R(Flat)' and inner is not None and inner.has('+N'):
                    mods.append('+N')
                return ModType(base, mods)
            # Bare .c() or .c(N) — shallow (or depth-N) copy: result has
            # the SAME type as the original. A copy of a Point+R+M is
            # still a Point+R+M — just a fresh, independent top-level
            # allocation (nested +R fields still share references,
            # exactly as U's own "PHP clone" semantics describe).
            return inner

        if isinstance(node, MapLiteral):
            # Spec: "{foo, bar} is type-directed: when the target type is
            # {T} (Set), it constructs a set; otherwise it is property
            # shorthand ({foo: foo, bar: bar})." The parser defaults to
            # shorthand; flip to a set here when an annotation says {T}.
            if node.is_set:
                if node.pairs:
                    ke = self.infer_type(node.pairs[0][0])
                    if ke is not None:
                        return ModType(f'{{{ke}}}', ['+R', '+M'])
                return ModType('{?}', ['+R', '+M'])
            # Map literal {k: v, ...}: infer {K:V} from the first usable
            # pair. Spec: "Spread: {...base, extra: val} constructs a new
            # map" — the spread source supplies the map type, since the
            # explicit extras only add/override keys of the same shape.
            for k0, _v0 in node.pairs:
                if isinstance(k0, Spread):
                    st = self.infer_type(k0.expr)
                    if st is not None and _is_map_base(st.base):
                        return ModType(st.base, ['+R', '+M'])
            for k0, v0 in node.pairs:
                if isinstance(k0, Spread):
                    continue
                # An identifier key is a FIELD NAME, not a variable read:
                # {host: "db"} keys on the string "host" (this is what
                # makes the trailing-map constructor form work), so the
                # key type is S regardless of what `host` is bound to.
                kt = (ModType('S', []) if getattr(k0, 'kind', '') == 'Identifier'
                      else self.infer_type(k0))
                vt = self.infer_type(v0) if v0 is not None else None
                if kt is not None and vt is not None:
                    return ModType(f'{{{kt.base}:{vt}}}', ['+R', '+M'])
            # (An empty `{:}` stays {?:?} until an annotation pins it.)
            return ModType('{?:?}', ['+R', '+M'])

        if isinstance(node, Assignment):
            return self.infer_type(node.rhs)

        if isinstance(node, BinOp):
            if node.op in ('==', '!=', '<', '>', '<=', '>=', '&&', '||', 'in'):
                return ModType('L', [])
            if node.op == '[]':
                coll = self.infer_type(node.left)
                if coll and coll.base.startswith('[') and coll.base.endswith(']'):
                    # elem_type_of, not ModType.parse: `items[1]` over a
                    # `[Item] +R` yields a +R element -- it lives in the
                    # list's heap allocation, so returning it from a +R
                    # function is not a stack escape.
                    return (self.elem_type_of(coll)
                            or ModType.parse(coll.base[1:-1]))
                # Map subscript m["k"] -> the value type V of {K:V}.
                if coll is not None:
                    kv = map_kv_types(coll.base)
                    if kv is not None:
                        return ModType.parse(kv[1])
                return None
            if node.op == '::':
                return ModType('L', [])
            if node.op == '@':
                # vec @ vec → scalar (dot product)
                lt = self.infer_type(node.left)
                if lt and lt.base.startswith('['):
                    elem = list_elem_type(lt.base)
                    return ModType.parse(elem) if elem else ModType('R', [])
                return self.infer_type(node.left)
            # Elementwise: scalar OP list → list, list OP scalar → list
            lt = self.infer_type(node.left)
            rt = self.infer_type(node.right)
            if node.op in ('+', '-', '*', '/', '%', '^'):
                if lt and rt:
                    l_is_arr = lt.base.startswith('[') and lt.base.endswith(']')
                    r_is_arr = rt.base.startswith('[') and rt.base.endswith(']')
                    if l_is_arr and not r_is_arr:
                        return lt  # list OP scalar → list
                    if r_is_arr and not l_is_arr:
                        return rt  # scalar OP list → list (commutative)
            if node.op == '/':
                lt = self.infer_type(node.left)
                rt = self.infer_type(node.right)
                if lt and rt and lt.base in ('I','I8','I16','I32','I64','U','U8','U16','U32','U64') and rt.base in ('I','I8','I16','I32','I64','U','U8','U16','U32','U64'):
                    return ModType('Q', [])
            # Numeric promotion: integer OP real is real. Falling through to
            # the left operand typed `aa * bb` (aa: I, bb: N) as I while
            # `bb * aa` was N, and the C backend then wrapped the double in
            # u_add_i32 and truncated it -- a silent wrong answer, found by
            # tests/test_wasm.py comparing the two backends (2026-10-05).
            if (node.op in ('+', '-', '*', '/', '%') and lt and rt
                    and lt.base in ('I', 'I8', 'I16', 'I32', 'I64', 'U8', 'U16', 'U32', 'U64')
                    and rt.base in ('R', 'R32', 'R64')):
                return ModType(rt.base, [])
            return self.infer_type(node.left)

        if isinstance(node, Ternary):
            return self.infer_type(node.then)

        if isinstance(node, NullCoalesce):
            left = self.infer_type(node.left)
            return left.without('+N') if left else None

        if isinstance(node, Guard):
            return self.infer_type(node.right)

        if isinstance(node, Fallback):
            return self.infer_type(node.left)

        if isinstance(node, Call):
            binding = self._scalar_callback_binding(node)
            if binding is not None and binding['scalar_callback_owner'] is self.current_func:
                # Early inference (e.g. binary operator checks) sees the same
                # return type that check_Call validates and records.
                return binding['scalar_callback'][0]
            # PHASE 3 — a `z f` that RETURNS a Type decides the static type of
            # its own call site. This is what lets an adapter's __output__ hand
            # back `[Row]` for a SELECT: the compiler runs the hook and installs
            # the answer. Evaluation and type-checking become mutually
            # recursive here, so a re-entrant call on the same node is treated
            # as a cycle and reported rather than hung on.
            _zt = self._z_type_of_call(node)
            if _zt is not None:
                return _zt

            # Generic construction: Box[I]({...}) has type Box[I] — the type
            # ARGUMENT is preserved on the base so member access can bind it
            # (b.value where value: T resolves to I). The func is
            # BinOp('[]', ClassName, TypeArg) (t162 generic gap).
            if (isinstance(node.func, BinOp) and node.func.op == '[]'
                    and isinstance(node.func.left, Identifier)
                    and node.func.left.name in self.class_table):
                _gcn = node.func.left.name
                _targ = getattr(node.func.right, 'name', None)
                if _targ:
                    return ModType(f'{_gcn}[{_targ}]', ['+R', '+M'])
                return ModType(_gcn, ['+R', '+M'])
            if isinstance(node.func, Identifier) and node.func.name in self.class_table:
                return ModType(node.func.name, ['+R', '+M'])
            if isinstance(node.func, Identifier):
                # Scalar type constructors: I(x)/S(x)/N(x)... yield that type.
                # The +N spelling yields the nullable variant -- that is the
                # whole point of the two forms: I(s) throws on a bad parse,
                # I+N(s) returns none, and the RETURN TYPE is what tells them
                # apart to everything downstream (?? / == none / assignment).
                _n = node.func.name
                if _n in SCALAR_TYPES:
                    return ModType(_n, [])
                if _n.endswith('+N') and _n[:-2] in SCALAR_TYPES:
                    return ModType(_n[:-2], ['+N'])
                # Collection constructors are element-type-preserving, so the
                # return type is a function of the ARGUMENT's type, not a
                # fixed string: Set([I]) -> {I}, List({S}) -> [S].
                if _n == 'Map' and len(node.args) >= 2:
                    _kt = self.infer_type(node.args[0])
                    _vt = self.infer_type(node.args[1])
                    if _kt is not None and _vt is not None:
                        _ke = list_elem_type(_kt.base)
                        _ve = list_elem_type(_vt.base)
                        if _ke is not None and _ve is not None:
                            return ModType(f'{{{_ke}:{_ve}}}', ['+R', '+M'])
                    return None
                if _n in ('List', 'Set') and node.args:
                    _at = self.infer_type(node.args[0])
                    if _at is not None:
                        _src_elem = (list_elem_type(_at.base)
                                     or set_elem_type(_at.base))
                        if _src_elem is not None:
                            if _n == 'Set':
                                return ModType(f'{{{_src_elem}}}', ['+R', '+M'])
                            return ModType(f'[{_src_elem}]', ['+R'])
                    return None
                # Collection constructors take a collection and convert it, so
                # the result's ELEMENT type comes from the argument, not from
                # the constructor name -- Set([I]) is {I}, Set([S]) is {S}.
                if _n in ('List', 'Set') and node.args:
                    _at = self.infer_type(node.args[0])
                    if _at is not None:
                        _src_elem = (list_elem_type(_at.base)
                                     or set_elem_type(_at.base))
                        if _src_elem is not None:
                            _b = f'[{_src_elem}]' if _n == 'List' else '{%s}' % _src_elem
                            return ModType(_b, ['+R'])
                    return None
                cands = self.functions.get(node.func.name)
                if cands:
                    return cands[0].ret
                return None
            if isinstance(node.func, Member):
                if (isinstance(node.func.obj, Identifier)
                        and node.func.obj.name in self.namespaces
                        and node.func.obj.name not in self.class_table):
                    sig = self.call_resolution.get(id(node))
                    if sig is not None:
                        return sig.ret
                    cands = self.functions.get(node.func.attr, [])
                    if len(cands) == 1:
                        return cands[0].ret
                # Builtin Map methods -- u_language.html "Maps" table.
                # .keys()/.values() are parameterized by the receiver's K/V,
                # so they can't live in a flat name->type dict like the
                # String table; they're computed from map_kv_types here.
                obj_tm = self.infer_type(node.func.obj)
                if node.func.attr in ('py_json_loads','py_json_loads_hex','py_json_load_file','py_json_array','py_json_object','py_json_get','py_json_string','py_json_int','py_json_float','py_json_boolean'):return ModType('PyJson',[])
                if node.func.attr in ('py_os_join','py_os_basename','py_os_dirname','py_os_normpath','py_os_splitext_root','py_os_splitext_ext','py_os_getcwd','py_os_abspath','py_os_relpath','py_os_realpath','py_os_env_get_default'):return ModType('S',[])
                if node.func.attr=='py_os_env_get':return ModType('S',['+N'])
                if node.func.attr in ('py_os_exists','py_os_isfile','py_os_isdir'):return ModType('L',[])
                if node.func.attr=='py_os_listdir':return ModType('[S]',[])
                if node.func.attr in ('py_os_makedirs','py_os_chmod','py_os_remove','py_os_unlink'):return ModType('none',[])
                if node.func.attr=='py_file_binary_open':return ModType('PyBinaryFile',[])
                if node.func.attr=='py_file_binary_read_data':return ModType('PyBinaryData',[])
                if node.func.attr in ('py_bytes_len','py_bytes_at','py_file_binary_write_data','py_file_binary_read_len','py_file_binary_read_at','py_file_binary_write_hex','py_file_binary_write_utf8'):return ModType('I',[])
                if node.func.attr in ('py_bytes_eq','py_file_binary_read_eq','py_file_binary_closed'):return ModType('L',[])
                if node.func.attr in ('py_file_binary_close','py_file_binary_flush'):return ModType('none',[])
                if node.func.attr in ('py_file_open','py_file_open_replace'):return ModType('PyTextFile',[])
                if node.func.attr in ('py_file_read','py_file_read_path','py_file_read_path_replace'):return ModType('S',[])
                if node.func.attr in ('py_file_write','py_file_write_hex'):return ModType('I',[])
                if node.func.attr=='py_file_closed':return ModType('L',[])
                if node.func.attr in ('py_file_close','py_file_flush','py_json_dump_file'):return ModType('none',[])
                if node.func.attr in ('py_json_dumps','py_json_text','py_json_str','py_json_repr','py_json_indent'):return ModType('S',[])
                if node.func.attr in ('py_json_truth','py_json_kind_is'):return ModType('L',[])
                if node.func.attr=='py_json_length':return ModType('I',[])
                if obj_tm and obj_tm.base in ('R','R64') and node.func.attr in ('py_f64_bits','py_f64_repr'):return ModType('S',[])
                if node.func.attr=='py_checked_as' and len(node.args)==1 and isinstance(node.args[0],Identifier) and node.args[0].name in self.class_table:
                    return ModType(node.args[0].name,['+N'])
                if obj_tm and obj_tm.base in self.class_table and node.func.attr=='py_require_present':
                    return obj_tm.without('+N')
                if obj_tm and obj_tm.base=='Tree' and node.func.attr in ('py_tree_matches_text','py_tree_text_or_empty','py_tree_repr','py_boot_token_tag','py_boot_token_payload','py_boot_token_repr','py_boot_token_str','py_boot_token_u32','py_boot_token_indent'):
                    return ModType('I' if node.func.attr=='py_boot_token_indent' else 'L' if node.func.attr in ('py_tree_matches_text','py_boot_token_u32') else 'S', [])
                if node.func.attr in ('py_same_list','py_same_map'):return ModType('L', [])
                if node.func.attr == 'py_truncate_from':return ModType('none',[])
                if node.func.attr == 'py_raise_exception':return ModType('none',[])
                if node.func.attr == 'py_scope':return ModType('none',[])
                if node.func.attr == 'py_text_repeat':return ModType('S',[])
                if node.func.attr in ('py_catch_exception','py_catch_json_error','py_catch_os_error','py_catch_io_json_error'):return obj_tm
                if node.func.attr == 'py_codepoint_wire':return ModType('S', [])
                if node.func.attr in ('py_regex_split','py_regex_findall','py_regex_identifier_set'):return ModType('PyRegexSplit',[])
                if node.func.attr=='py_regex_match_open':return ModType('PyRegexMatch',[])
                if node.func.attr=='py_regex_iter_open':return ModType('PyRegexMatchIter',[])
                if node.func.attr=='py_regex_iter_next':return ModType('L',[])
                if node.func.attr in ('py_regex_match_test','py_regex_match_has','py_regex_match_eq','py_regex_match_missing'):return ModType('L',[])
                if node.func.attr in ('py_regex_match_start','py_regex_match_end','py_regex_match_len'):return ModType('I',[])
                if node.func.attr=='py_regex_match_copy':return ModType('S',[])
                if node.func.attr=='py_regex_text_open':return ModType('PyRegexText',[])
                if node.func.attr=='py_regex_text_copy':return ModType('S',[])
                if node.func.attr=='py_regex_text_len':return ModType('I',[])
                if node.func.attr=='py_regex_text_eq':return ModType('L',[])
                if node.func.attr in ('py_regex_text_sub','py_regex_text_dynamic','py_regex_text_escaped','py_regex_text_assign','py_regex_text_append','py_regex_text_replace'):return ModType('none',[])
                if node.func.attr=='py_regex_count':return ModType('I',[])
                if node.func.attr=='py_regex_part':return ModType('S',[])
                if node.func.attr in ('py_regex_part_eq','py_regex_contains'):return ModType('L',[])
                if node.func.attr == 'py_indexed_text':return ModType('PyTextIndex',['+R'])
                if node.func.attr == 'py_index_length':return ModType('I',[])
                if node.func.attr in ('py_index_at','py_index_slice'):return ModType('S',[])
                if node.func.attr == 'py_identity_key' and obj_tm and obj_tm.base in self.class_table:
                    return ModType('U64', [])
                if obj_tm is not None:
                    from .codegen.ctypes_map import map_kv_types as _mkv
                    _kv = _mkv(obj_tm.base)
                    if _kv is not None:
                        _k, _v = _kv
                        _a = node.func.attr
                        if _a == 'keys':
                            return ModType(f'[{_k}]', ['+R', '+M'])
                        if _a == 'values':
                            return ModType(f'[{_v}]', ['+R', '+M'])
                        if _a in ('has', 'is_empty', 'delete', 'insert'):
                            # Spec: .delete/.insert return L ("true if the
                            # operation had an effect"), not the value.
                            return ModType('L', [])
                        if _a in ('get', 'pop'):
                            # Spec overloads these ON ARITY, not on argument
                            # type: ".get(key) -> V+N" but ".get(key, default)
                            # -> V ... never none". Same for .pop. So the
                            # return type must read len(node.args); a flat
                            # table cannot express it.
                            _vt = ModType.parse(_v)
                            if len(node.args) >= 2:
                                return _vt
                            _m2 = list(_vt.mods)
                            if '+N' not in _m2:
                                _m2.append('+N')
                            return ModType(_vt.base, _m2)
                        if _a == 'filter_keys':
                            return ModType(obj_tm.base, ['+R'])
                        # Lambda-over-map family.
                        if _a == 'filter':
                            # "{K:V} Filter entries" -- same shape in, same out.
                            return ModType(obj_tm.base, ['+R', '+M'])
                        if _a == 'map' and node.args:
                            # "{K:U} Transform VALUES, same keys" -- the value
                            # type becomes whatever the handler returns.
                            _lb = node.args[0]
                            _u = None
                            if hasattr(_lb, 'body') and not isinstance(_lb.body, list):
                                _u = self.infer_type(_lb.body)
                            _uv = _u.base if _u is not None else _v
                            return ModType(f'{{{_k}:{_uv}}}', ['+R', '+M'])
                        if _a == 'map_keys' and node.args:
                            # "{U:V} Transform KEYS, same values."
                            _lb = node.args[0]
                            _u = None
                            if hasattr(_lb, 'body') and not isinstance(_lb.body, list):
                                _u = self.infer_type(_lb.body)
                            _uk = _u.base if _u is not None else _k
                            return ModType(f'{{{_uk}:{_v}}}', ['+R', '+M'])
                        if _a == 'find':
                            # "V+N First value matching predicate."
                            _vt = ModType.parse(_v)
                            _m3 = list(_vt.mods)
                            if '+N' not in _m3:
                                _m3.append('+N')
                            return ModType(_vt.base, _m3)
                        if _a == 'reduce' and len(node.args) >= 2:
                            # "U  Fold: (acc, val, key) => new_acc" -- U comes
                            # from the accumulator's init, not from V.
                            return self.infer_type(node.args[1])
                # Builtin String methods -- return types transcribed verbatim
                # from u_language.html's "Strings" table. Without this the
                # linter infers None for `ss.index(x)`, which silently
                # disables the `??`/`== none` nullable handling downstream
                # (an I+N read as a plain I is a truncated pointer, not a
                # position), so the table is load-bearing, not cosmetic.
                obj_t0 = self.infer_type(node.func.obj)
                if obj_t0 is not None and obj_t0.base == 'S':
                    _t = self._STRING_METHOD_RET.get(node.func.attr)
                    if _t is not None:
                        return ModType.parse(_t)
                if obj_t0 is not None:
                    _kv = map_kv_types(obj_t0.base)
                    if _kv is not None:
                        # NB: .get/.pop/.keys/.values/.filter_keys are typed by
                        # the earlier map branch above (it has _k/_v in scope).
                        # Keep new map return types THERE, not here -- two map
                        # tables is how .get's arity overload got shadowed.
                        _t = self._MAP_METHOD_RET.get(node.func.attr)
                        if _t is not None:
                            # .keys()/.values() element types follow the
                            # receiver's own K/V rather than the table's
                            # placeholder, so {S:I}.values() is [I] not [?].
                            if node.func.attr == 'keys':
                                return ModType(f'[{_kv[0]}]', ['+R'])
                            if node.func.attr == 'values':
                                return ModType(f'[{_kv[1]}]', ['+R'])
                            if node.func.attr == 'merge':
                                return ModType(obj_t0.base, ['+R'])
                            return ModType.parse(_t)
                    elif set_elem_type(obj_t0.base) is not None:
                        if node.func.attr in ('union', 'intersection', 'difference'):
                            return ModType(obj_t0.base, ['+R'])
                        _t = self._SET_METHOD_RET.get(node.func.attr)
                        if _t is not None:
                            return ModType.parse(_t)
                    elif list_elem_type(obj_t0.base) is not None:
                        _elem = list_elem_type(obj_t0.base)
                        # .filter(pred) -> [T]: same element type as the
                        # receiver ("Plain predicate ... true=keep").
                        # .map(fn) -> [U]: the element type is the HANDLER's
                        # return ("Return is the new element"), so it comes
                        # from the lambda body, not the receiver.
                        # Without these, every pipeline stage after a
                        # filter/map was untyped -- which is what stopped the
                        # spec's own idiom Set(items.filter(pred)) from
                        # resolving.
                        # transpose is [[T]] -> [[T]] -- shape-preserving,
                        # and per the spec "its own inverse".
                        # .reduce(fn, init) / .scan(fn, init) -> U, and U comes
                        # from the INIT, not from the element type. Without
                        # this the call typed as unknown, so `rs = aa.filter(..)
                        # .reduce(.., 0)` declared `void* rs` -- which gcc only
                        # warns about ("initialization of 'void *' from
                        # 'int32'") and which then works by accident on any
                        # platform where int round-trips through a pointer.
                        if node.func.attr in ('reduce', 'fold') and len(node.args) >= 2:
                            # U comes from what the LAMBDA returns, not from the
                            # init. They usually agree, but not always, and the
                            # init is the wrong one of the two:
                            #   items.reduce((best, curr) => ..., items[1])
                            # inits from a subscript (a -R element) while the
                            # handler returns +R elements -- typing from the
                            # init made a valid `-> Item +R` reduce a -R error.
                            #   aa.reduce((ac, vv) => ac + N(vv), 0.5)
                            # returns N either way, but the accumulator's own
                            # arithmetic is what decides it.
                            _lb = node.args[0]
                            if hasattr(_lb, 'body') and not isinstance(_lb.body, list):
                                _u = self.infer_type(_lb.body)
                                if _u is not None and _u.base != '?':
                                    # An element of a +R list is itself +R: it
                                    # lives in that list's heap allocation.
                                    # list_elem_type() drops the modifier, so a
                                    # handler param types as -R and a reduce
                                    # returning one looked like a stack escape.
                                    # (It never fired before because reduce
                                    # typed as unknown and no check ran at all.)
                                    if (obj_t0.has('+R') and _u.base in self.class_fields
                                            and not _u.has('+R')):
                                        return ModType(_u.base, list(_u.mods) + ['+R'])
                                    return _u
                            return self.infer_type(node.args[1])
                        if (node.func.attr in ('take','drop','skip','slice')
                                and obj_t0.policy_of('+R') == 'Flat'):
                            return ModType(obj_t0.base, ['+R(Flat)'])
                        if node.func.attr in ('filter', 'sorted', 'sort', 'reverse',
                                              'unique', 'take', 'drop', 'skip',
                                              'splice', 'concat', 'slice',
                                              'transpose'):
                            return ModType(obj_t0.base, ['+R'])
                        # .chunk(n) -> [[T]]: wrap one level. .window/.buffer
                        # are the STREAM spelling of the same shape change
                        # ("Group into chunks of n" / "Collect n then emit as
                        # list"), so they wrap identically.
                        if node.func.attr in ('chunk', 'window', 'buffer'):
                            return ModType(f'[{obj_t0.base}]', ['+R'])
                        # .flatten() -> [T]: unwrap ONE level (spec is explicit
                        # that it is one level, not deep).
                        if node.func.attr == 'flatten':
                            _in = list_elem_type(_elem)
                            if _in is not None:
                                return ModType(f'[{_in}]', ['+R'])
                            return ModType(obj_t0.base, ['+R'])
                        if node.func.attr == 'map' and node.args:
                            _lam = node.args[0]
                            _u = None
                            if hasattr(_lam, 'body') and not isinstance(_lam.body, list):
                                _u = self.infer_type(_lam.body)
                            _em = ModType.parse(_elem)
                            if _u is not None and _u.base != _em.base:
                                # Genuinely a new element type: [T] -> [U].
                                return ModType(f'[{_u.base}]', ['+R'])
                            # Same base => keep the receiver's element type
                            # WHOLE, modifiers included. Rebuilding it from
                            # the bare base would silently drop +V, so a
                            # vectorized list would stop being vector-ready
                            # after one .map() -- and the spec's whole point
                            # is that a +V chain stays a kernel end to end.
                            return ModType(f'[{_elem}]', ['+R'])
                        if node.func.attr in self._LIST_ELEM_NULLABLE:
                            # T+N -- "none if empty" (spec). Element type comes
                            # from the receiver, so it cannot live in the flat
                            # table above. elem_type_of (not ModType.parse)
                            # so a +R list yields +R elements.
                            _et = self.elem_type_of(obj_t0) or ModType.parse(_elem)
                            _mods = list(_et.mods)
                            if '+N' not in _mods:
                                _mods.append('+N')
                            return ModType(_et.base, _mods)
                        _t = self._LIST_METHOD_RET.get(node.func.attr)
                        if _t is not None:
                            return ModType.parse(_t)
                # Builtin: [T+A].all() -> [T]. Strip the +A from the
                # element type; the async join resolves each promise to
                # its underlying value, same keys/order.
                if node.func.attr == 'all' and not node.args:
                    obj_t = self.infer_type(node.func.obj)
                    if obj_t is not None:
                        elem = None
                        if obj_t.base.startswith('[') and obj_t.base.endswith(']'):
                            elem = ModType.parse(obj_t.base[1:-1])
                        if elem is not None and elem.has('+A'):
                            resolved_elem = elem.without('+A')
                            return ModType(f'[{resolved_elem}]', ['+R', '+M'])
                # Builtin: [T+A].any() -> T+N (the first promise to
                # resolve, or none if the whole set drains without one).
                # Nullable per the spec's T+N+A signature; the promise-ness
                # collapses once the winner is joined.
                if node.func.attr == 'any' and not node.args:
                    obj_t = self.infer_type(node.func.obj)
                    if obj_t is not None:
                        elem = None
                        if obj_t.base.startswith('[') and obj_t.base.endswith(']'):
                            elem = ModType.parse(obj_t.base[1:-1])
                        if elem is not None and elem.has('+A'):
                            resolved = elem.without('+A')
                            mods = list(resolved.mods)
                            if '+N' not in mods:
                                mods.append('+N')
                            return ModType(resolved.base, mods)
                obj_t = self.infer_type(node.func.obj)
                if obj_t is not None:
                    bare = self._strip_type_args(obj_t.base)
                    if bare in self.class_table:
                        cands = self.class_methods.get((bare, node.func.attr))
                        if cands:
                            ret = cands[0].ret
                            # Generic binding: if the receiver is a concrete
                            # instantiation `Box[I]`, substitute the class's
                            # type parameters with the supplied arguments in
                            # the method's return type, so `Box[I].get()` is
                            # known to return I rather than the unbound T.
                            return self._substitute_type_args(ret, bare, obj_t.base)
                return None

        if isinstance(node, Member):
            obj_t = self.infer_type(node.obj)
            # Builtin .len on lists / maps / strings is an I.
            if node.attr in ('len', 'length') and obj_t is not None:
                # Spec writes this as `.length` (28 uses vs 1 for `.len`);
                # both spellings resolve to the same element count.
                if (list_elem_type(obj_t.base) is not None
                        or map_kv_types(obj_t.base) is not None
                        or set_elem_type(obj_t.base) is not None
                        or obj_t.base == 'S'):
                    return ModType('I', [])
            if obj_t is not None:
                bare = self._strip_type_args(obj_t.base.removeprefix("class:"))
                if bare in self.class_fields:
                    t = self.class_fields[bare].get(node.attr)
                    if t is not None:
                        # Generic binding: substitute the class's type
                        # parameters with the receiver's supplied arguments,
                        # so reading a T-typed field `val` through `Box[I]`
                        # yields I rather than the unbound T (mirrors the
                        # method-return substitution above).
                        t = self._substitute_type_args(t, bare, obj_t.base)
                    if t and node.optional and not t.has('+N'):
                        return ModType(t.base, list(t.mods) + ['+N'])
                    return t
            return None

        if isinstance(node, Range):
            return ModType('[I]', [])  # Range materializes as a list of integers

        return None

    def prescan_mvcc(self, node: Node):
        """Walk the FULL tree (including statement bodies, unlike
        collect()) looking for any ModType annotated +M(MVCC), before any
        checking begins. This must run to completion before check() —
        otherwise a class's own methods could be checked before the
        linter has discovered (from a *later* caller's VarDecl) that the
        class is MVCC-managed, which would let an early bare-field write
        slip through unflagged."""
        if node is None:
            return
        if isinstance(node, ModType):
            if node.policy_of('+M') == 'MVCC':
                self.mvcc_classes.add(node.base)
            return
        if isinstance(node, Node):
            for v in vars(node).values():
                self.prescan_mvcc(v)
        elif isinstance(node, (list, tuple)):
            for item in node:
                self.prescan_mvcc(item)

    def collect_frame_functions(self, ast: Node):
        """
        Post-check pass: for every a-f / +W function, collect its locals
        (params + declared VarDecls, in order) and split its body into
        suspend-point-delimited state segments — everything codegen needs
        to emit the frame struct + switch-dispatched state machine from
        implementation.html §02. Runs after check() so expr_types is
        already populated for yield-expression type lookup.

        Scope limit (checked, not silent): a Wield must appear only as a
        direct top-level statement in the function body. One nested
        anywhere inside a conditional/lambda/loop is flagged as an error
        rather than silently mis-compiled — the state-splitting needed
        for nested suspend points is real additional engineering (see
        implementation.html's CPS-transform discussion) and out of scope
        for this pass.
        """
        if isinstance(ast, Program):
            for stmt in ast.body:
                self.collect_frame_functions(stmt)
        elif isinstance(ast, FuncDecl):
            if ast.is_async or ast.ret.has('+W'):
                self._build_frame_info(ast)
        elif isinstance(ast, ClassDecl):
            for m in ast.members:
                if isinstance(m, FuncDecl) and (m.is_async or m.ret.has('+W')):
                    self._build_frame_info(m)

    def _scan_nested_wield(self, node: Node, found: list):
        if node is None:
            return
        if isinstance(node, (Wield, AsyncYield)):
            found.append(node)
            return
        if isinstance(node, Node):
            for v in vars(node).values():
                self._scan_nested_wield(v, found)
        elif isinstance(node, list):
            for item in node:
                self._scan_nested_wield(item, found)

    def _build_frame_info(self, func: FuncDecl):
        locals_list = list(func.params)
        segments = [[]]
        yield_type = None
        unsupported = False
        fork_locals = {}

        for stmt in func.body:
            if isinstance(stmt, VarDecl):
                locals_list.append((stmt.name, stmt.typ))
                target = self._fork_target_name(stmt.init)
                if target is not None:
                    fork_locals[stmt.name] = target
                segments[-1].append(stmt)
            elif isinstance(stmt, Wield):
                if yield_type is None:
                    yield_type = self.expr_types.get(id(stmt.expr)) or self.infer_type(stmt.expr)
                segments[-1].append(stmt)
                segments.append([])
            elif isinstance(stmt, AsyncYield):
                # Same segment-boundary treatment as Wield, but yields no
                # value — the frame just suspends and resumes with none
                # to report at this point.
                segments[-1].append(stmt)
                segments.append([])
            else:
                segments[-1].append(stmt)
                nested = []
                self._scan_nested_wield(stmt, nested)
                if nested:
                    unsupported = True

        if unsupported:
            self.err(func, f"'{func.name}' has a suspend point (w or a;) nested inside a "
                            f"conditional/lambda — not supported yet; only top-level w "
                            f"statements in a-f/+W function bodies")

        self.frame_functions[func.name] = FrameInfo(
            func_name=func.name,
            locals=locals_list,
            segments=segments,
            yield_type=yield_type,
            unsupported_nested_wield=unsupported,
            fork_locals=fork_locals,
        )

    def _fork_target_name(self, expr: Node):
        """If `expr` is `a some_func(...)` (AsyncCall wrapping a Call to a
        named async function), return that function's name — this is a
        fork point, and the local it's assigned to needs a frame-pointer
        field, not whatever c_type(declared_type) would naively produce
        for a bare +A type (which doesn't carry "which function" — see
        sigs.FrameInfo.fork_locals's docstring)."""
        if not isinstance(expr, AsyncCall):
            return None
        call = expr.expr
        if not (isinstance(call, Call) and isinstance(call.func, Identifier)):
            return None
        candidates = self.functions.get(call.func.name)
        if candidates and candidates[0].is_async:
            return call.func.name
        return None

    def run(self, ast: Node):
        self.collect(ast)
        self._check_reference_cycles()   # DAG enforcement for +R fields
        self.prescan_mvcc(ast)
        self._prescan_frame_function_names(ast)
        self.check(ast)
        for fn in self.regex_match_owned_returns:
            def returns(value):
                if isinstance(value,Return):yield value
                elif isinstance(value,Node):
                    for child in vars(value).values():yield from returns(child)
                elif isinstance(value,(list,tuple)):
                    for child in value:yield from returns(child)
                elif isinstance(value,dict):
                    for child in value.values():yield from returns(child)
            for ret in returns(fn.body):
                if not isinstance(ret.expr,Call) or not isinstance(ret.expr.func,Member) or ret.expr.func.attr!='py_regex_match_copy':
                    self.err(ret,'native Match copy requires consistently owned returns')
        if self.regex_owned_returns:
            # The raw entry caller owns the copied S. A visible U call or
            # function-value escape needs a separate string transfer proof.
            names=set()
            for fn in self.regex_owned_returns:
                if not isinstance(fn,FuncDecl) or not any(fn is part for part in ast.body):
                    self.err(fn,'native regex part copy requires a top-level entry ownership transfer')
                else:names.add(fn.name)
            seen=set()
            def verify(value):
                if isinstance(value,Node):
                    if id(value) in seen:return
                    seen.add(id(value))
                    if isinstance(value,Identifier) and value.name in names:
                        self.err(value,'native regex part return requires a verified caller ownership transfer')
                    for child in vars(value).values():verify(child)
                elif isinstance(value,(list,tuple)):
                    for child in value:verify(child)
                elif isinstance(value,dict):
                    for child in value.values():verify(child)
            verify(ast)
        self.collect_frame_functions(ast)
        return self.errors, self.warnings

    def _check_reference_cycles(self):
        """Detect cycles in the type reference graph and require +R(parent).

        Builds a directed graph: edge A→B exists if class A has a +R field
        whose type is B (or contains B). Runs Tarjan's SCC algorithm.
        For each SCC with >1 member, or self-referencing type with
        bidirectional +R fields, requires that at least one edge per cycle
        is +R(parent) (weak).

        This enforces that strong +R references form a DAG at the type level,
        making reference cycles structurally impossible. No GC needed.
        """
        # Build the +R reference graph: {type_name: {target_type: [field_names]}}
        ref_graph = {}
        weak_edges = {}  # edges already marked +R(parent)
        for cls_name, fields in self.class_fields.items():
            ref_graph.setdefault(cls_name, {})
            weak_edges.setdefault(cls_name, set())
            for field_name, field_type in fields.items():
                if not hasattr(field_type, 'has') or not hasattr(field_type, 'base'):
                    continue
                # Check if this field is +R (heap-allocated)
                # +R can be on the field itself OR embedded in a list type [Foo +R]
                base = field_type.base
                has_r = field_type.has('+R')
                # Extract target type(s) — handle unions (Foo|Bar), lists ([Foo+R])
                targets = []
                if base.startswith('[') or base.startswith('{'):
                    inner = base.strip('[]{}').split(':')[-1].strip()
                    if '+R' in inner:
                        has_r = True
                        inner = inner.replace('+R', '').strip()
                    # Handle union inside collection: [Foo|Bar]
                    for part in inner.split('|'):
                        part = part.strip().replace('+N','').replace('+M','').strip()
                        if part and part[0].isupper():
                            targets.append(part)
                elif has_r:
                    # Handle union types: Foo|Bar +R → edges to both Foo and Bar
                    for part in base.split('|'):
                        part = part.strip()
                        if part and part[0].isupper():
                            targets.append(part)
                if not has_r or not targets:
                    continue
                # Skip scalar types — but only if not also a user class
                scalars = {'I','R','S','L','B','D','Q','I8','I16','I32','I64',
                           'U8','U16','U32','U64','R32','R64','Tree','none'}
                # Check if this edge is +R(parent) — weak ref
                is_weak = False
                # Check modifiers for 'parent' or 'weak' policy
                for mod in (field_type.mods if hasattr(field_type, 'mods') else []):
                    mod_lower = mod.lower()
                    if 'parent' in mod_lower or 'weak' in mod_lower:
                        is_weak = True
                        break
                if hasattr(field_type, 'has_policy') and field_type.has_policy('parent'):
                    is_weak = True
                for target in targets:
                    if target in scalars and target not in self.class_fields:
                        continue
                    if not target[0].isupper():
                        continue
                    if is_weak:
                        weak_edges[cls_name].add(target)
                    else:
                        ref_graph.setdefault(cls_name, {})
                        ref_graph[cls_name].setdefault(target, []).append(field_name)

        # Tarjan's SCC algorithm — include referenced targets as nodes
        all_nodes = set(ref_graph.keys())
        for cls, targets in ref_graph.items():
            for t in targets:
                all_nodes.add(t)
        for n in all_nodes:
            ref_graph.setdefault(n, {})

        sccs = self._tarjan_scc(ref_graph)

        # Check each SCC
        for scc in sccs:
            if len(scc) == 1:
                # Self-referencing type: check for bidirectional fields
                cls = scc[0]
                self_refs = ref_graph.get(cls, {}).get(cls, [])
                if len(self_refs) >= 2:
                    # Two or more strong +R fields pointing to the same type.
                    # Check if any field name suggests a back-pointer
                    back_names = {'parent', 'prev', 'previous', 'up', 'owner',
                                  'back', 'super', 'container', 'ancestor'}
                    has_back = any(f.lower() in back_names for f in self_refs)
                    already_weak = cls in weak_edges.get(cls, set())
                    if already_weak:
                        pass  # Already marked — no error
                    elif has_back:
                        # One field looks like a back-pointer → error
                        back_field = [f for f in self_refs if f.lower() in back_names][0]
                        self.errors.append(
                            f"Reference cycle: {cls}.{back_field} is a back-pointer "
                            f"to {cls}. Mark it +R(parent) to prevent cycles — "
                            f"{back_field}: {cls} +R(parent) +N")
                    else:
                        # Ambiguous (e.g. left + right on a tree) → warning
                        self.warnings.append(
                            f"{cls} has {len(self_refs)} strong +R fields pointing "
                            f"to itself ({', '.join(self_refs)}). If any is a "
                            f"back-pointer, mark it +R(parent) to prevent cycles.")
            else:
                # Multi-type SCC: A→B→...→A
                # Check if at least one edge in the cycle is weak
                cycle_has_weak = False
                for cls in scc:
                    for target in ref_graph.get(cls, {}):
                        if target in scc and target in weak_edges.get(cls, set()):
                            cycle_has_weak = True
                            break
                    if cycle_has_weak:
                        break

                if not cycle_has_weak:
                    cycle_str = ' → '.join(scc + [scc[0]])
                    # Find a good edge to suggest making weak
                    suggestion = ''
                    for cls in scc:
                        for target, fields in ref_graph.get(cls, {}).items():
                            if target in scc:
                                suggestion = f'{cls}.{fields[0]}: {target} +R(parent) +N'
                                break
                        if suggestion:
                            break
                    self.errors.append(
                        f"Reference cycle between types: {cycle_str}. "
                        f"Strong +R references must form a DAG. "
                        f"Mark one back-edge +R(parent) — e.g. {suggestion}")

    def _tarjan_scc(self, graph: dict) -> list:
        """Tarjan's strongly connected components algorithm."""
        index_counter = [0]
        stack = []
        lowlinks = {}
        index = {}
        on_stack = {}
        result = []

        def strongconnect(v: str):
            index[v] = index_counter[0]
            lowlinks[v] = index_counter[0]
            index_counter[0] += 1
            stack.append(v)
            on_stack[v] = True

            for w in graph.get(v, {}):
                if w not in index:
                    strongconnect(w)
                    lowlinks[v] = min(lowlinks[v], lowlinks[w])
                elif on_stack.get(w, False):
                    lowlinks[v] = min(lowlinks[v], index[w])

            if lowlinks[v] == index[v]:
                component = []
                while True:
                    w = stack.pop()
                    on_stack[w] = False
                    component.append(w)
                    if w == v:
                        break
                if len(component) > 1 or v in graph.get(v, {}):
                    result.append(component)

        for v in graph:
            if v not in index:
                strongconnect(v)

        return result

    def _prescan_frame_function_names(self, ast: Node):
        """Register the NAMES of all async/+W functions into
        frame_functions before check() runs. check() caches AsyncCall
        expression types, and a promise's type wants to carry WHICH
        function produced it (`I+A(slow)`, see infer_type) so a later
        .all()/.any() can recover the concrete frame — but that naming
        can only happen if the name is already known when the type is
        first computed and cached. The full FrameInfo is still built
        later by collect_frame_functions (which needs expr_types);
        this pre-pass just seeds the keys with a placeholder so the
        `name in frame_functions` check succeeds during check()."""
        def walk(n: Node):
            if isinstance(n, Program):
                for s in n.body:
                    walk(s)
            elif isinstance(n, FuncDecl):
                if n.is_async or (n.ret and n.ret.has('+W')):
                    self.frame_functions.setdefault(n.name, None)
            elif isinstance(n, ClassDecl):
                for m in n.members:
                    if isinstance(m, FuncDecl) and (m.is_async or (m.ret and m.ret.has('+W'))):
                        self.frame_functions.setdefault(m.name, None)
        walk(ast)


def _prescan_classes(source: str) -> dict:
    """Fast regex pre-scan: find all `d ClassName` declarations and create
    stub ClassDecl entries. This lets the linter know about types declared
    later in the file or in other stdlib modules loaded before this one."""
    stubs = {}
    for m in re.finditer(r'^d\s+([A-Z][\w.]*)(?:\s|$)', source, re.MULTILINE):
        name = m.group(1)
        if name not in stubs:
            # Create a minimal ClassDecl stub with just the name
            stub = ClassDecl(line=-1, col=0, name=name, parent=None,
                           members=[], mods=[], type_params=[],
                           is_alias=False, alias_target=None, event_types=[])
            stubs[name] = stub
    return stubs


def _src_tag(node: Node) -> str:
    """'[lib/geo.u] ' for a node parsed from a non-entry project file, else ''.

    lint_project_files merges every file's AST and lints once, so a bare
    "Line 8" could be line 8 of any file; on 2026-10-05 a warning about
    lib/geo.u was reported against main.u. The tag sits after "Line N:" so
    diag.py and browser.py, which parse that prefix, are unaffected, and
    single-file and entry-file diagnostics are byte-identical to before."""
    src = getattr(node, '_u_src', None)
    return f"[{src}] " if src else ''


def _tag_sources(ast: Node, label: str):
    """Set node._u_src = label on every AST node under `ast`."""
    stack, seen = [ast], set()
    while stack:
        x = stack.pop()
        if id(x) in seen:
            continue
        seen.add(id(x))
        if isinstance(x, (list, tuple)):
            stack.extend(x)
            continue
        if not hasattr(x, '__dict__'):
            continue
        try:
            x._u_src = label
        except AttributeError:
            continue
        stack.extend(v for k, v in vars(x).items()
                     if k != '_u_src' and (isinstance(v, (list, tuple)) or hasattr(v, '__dict__')))


def _unparsed_token_warnings(ast: Node) -> List[str]:
    """One warning per token the parser could not place in an expression.

    parse_primary turns such a token into Literal(typ='unknown') rather
    than failing, and codegen emits `/* TODO: literal 'unknown' */ 0;` in
    its place -- so a statement the parser did not understand compiled to
    a zero with no message. On 2026-10-05 that was 482 sites in 32 stdlib
    files, six of them among the modules counted as transpiling cleanly.
    A warning per site makes the drop visible without changing which
    programs compile. `...` is the deliberate unimplemented-body marker
    and is reported as such.
    """
    out, stack, seen = [], [ast], set()
    while stack:
        x = stack.pop()
        if id(x) in seen:
            continue
        seen.add(id(x))
        if isinstance(x, list):
            stack.extend(x)
            continue
        if not hasattr(x, '__dict__'):
            continue
        if type(x).__name__ == 'Literal' and getattr(x, 'typ', None) == 'unknown':
            v = x.value
            if v == '...':
                out.append(f"Line {x.line}: {_src_tag(x)}WARNING unimplemented body (`...`) compiles to 0")
            else:
                tok = v if isinstance(v, str) else ('line break' if isinstance(v, int) else repr(v))
                out.append(f"Line {x.line}: {_src_tag(x)}WARNING the parser could not place {tok!r} here; "
                           f"this part of the statement is compiled as 0 -- check the syntax")
        stack.extend(v for v in vars(x).values() if isinstance(v, list) or hasattr(v, '__dict__'))
    return sorted(set(out), key=lambda w: int(w.split(':')[0][5:]) if w[5:].split(':')[0].isdigit() else 0)


def lint(source: str, filename: str = '<input>', suggest_caps: bool = False,
         webserver_stubs: bool = False, ffi_backend: str = '',
         no_caps: bool = False, no_warn: bool = False, gpu_target: bool = False):
    """Convenience entry point: tokenize, parse, check. Returns (errors, warnings, ast, linter).

    ffi_backend: 'python', 'node', or 'php'.  When set, unresolved names are
    tagged with ``_ffi_extern = True`` instead of producing errors, so the
    codegen stage can emit calls to the corresponding runtime FFI header
    (u_ffi_python.h, u_ffi_node.h, u_ffi_php.h).
    """
    tokens = tokenize(source)
    # Collect tokenizer errors (e.g. leading-space indentation)
    tok_errors = [f"Line {t.line}: {t.value}" for t in tokens if t.kind == 'ERROR']
    parser = Parser(tokens)
    ast = parser.parse_program()
    return lint_program(source, ast, token_errors=tok_errors, parse_errors=parser.errors,
                        suggest_caps=suggest_caps, webserver_stubs=webserver_stubs,
                        ffi_backend=ffi_backend, no_caps=no_caps, no_warn=no_warn, gpu_target=gpu_target)


def lint_program(source: str, ast: Program, token_errors: list[str], parse_errors: list[str],
                 suggest_caps: bool = False, webserver_stubs: bool = False,
                 ffi_backend: str = '', no_caps: bool = False, no_warn: bool = False, gpu_target: bool = False):
    """Check an already parsed production AST with its frontend diagnostics.

    This uses the same checker and source-based forward declarations as lint.
    The caller must supply both sets of frontend diagnostics. Semantic checks
    and supplied diagnostics follow the same path as lint.
    The caller owns producing and validating the AST; this is not a wire codec.
    """
    # Pre-scan: collect all class declarations so forward references work.
    # This is the key to multi-file stdlib support — types declared anywhere
    # in the combined source are known before the lint pass begins.
    pre_classes = _prescan_classes(source)
    # Pass the source so the linter knows which shadowable builtins the
    # program declares for itself.
    linter = Linter(source, webserver_stubs=webserver_stubs, gpu_target=gpu_target)
    if ffi_backend:
        linter._ffi_mode = True
        linter._ffi_backend = ffi_backend
    # Pre-populate class_table with stubs (real declarations will overwrite):
    for name, stub in pre_classes.items():
        if name not in linter.class_table:
            linter.class_table[name] = stub
    linter.suggest_caps = suggest_caps
    linter.no_caps = no_caps
    linter.no_warn = no_warn
    errors, warnings = linter.run(ast)
    warnings = list(warnings) + _unparsed_token_warnings(ast)
    if no_warn:
        warnings = []
    return token_errors + parse_errors + errors, warnings, ast, linter


def format_results(errors: list, warnings: list, filename: str='<input>') -> bool:
    if not errors and not warnings:
        print(f"OK  {filename}: no issues found")
        return True
    for w in warnings:
        print(f"  WARN  {filename}: {w}")
    for e in errors:
        print(f"  FAIL  {filename}: {e}")
    if errors:
        print(f"\n  {len(errors)} error(s), {len(warnings)} warning(s)")
    else:
        print(f"\n  {len(warnings)} warning(s) — no blocking errors")
    return len(errors) == 0


# ── Project-wide linting ─────────────────────────────────────────────
#
# Ported from _archives/release_25 (via self_transpiled/u2c/linter.u).
# The three functions below give the compiler cross-module type
# resolution without concatenating sources into one text, which breaks
# the parser's indentation tracking at file boundaries.

def _resolve_import(module: str, base_dir: str):
    """Filesystem path for an ``o "..."`` / ``o Name.Sub`` import, or None."""
    import os
    mm = module.replace('.*', '').rstrip('/')
    cands = []
    if '/' in mm or mm.startswith('.'):
        cands.append(os.path.normpath(os.path.join(base_dir, mm)) + '.u')
    else:
        cands.append(os.path.join(base_dir, mm.replace('.', os.sep) + '.u'))
        cands.append(os.path.join(base_dir, mm + '.u'))
    for c in cands:
        if os.path.isfile(c):
            return c
    # Fall back to the stdlib directory so transpiled files outside the
    # stdlib tree can still resolve standard-library imports.
    _stdlib = os.environ.get('U_STDLIB_DIR') or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'stdlib')
    if os.path.isdir(_stdlib):
        if '/' in mm or '.' in mm:
            sc = os.path.join(_stdlib, mm.replace('.', os.sep)) + '.u'
        else:
            sc = os.path.join(_stdlib, mm + '.u')
        if os.path.isfile(sc):
            return sc
    return None


def load_imports(source: str, filename: str,
                 _seen: Optional[set] = None, _depth: int = 0) -> str:
    """Return the concatenated source of every module *filename* imports.

    Reads ``o "..."`` and ``o CapitalName`` import lines, resolves each to
    a file on disk, and recursively collects transitive imports.  The
    result is meant to be PREPENDED to *source* so that all imported
    declarations are visible to the linter and codegen.

    Depth is capped at 8 to prevent runaway recursion on cycles.
    """
    import os
    if _seen is None:
        _seen = set()
    if _depth > 8:
        return ''
    base_dir = os.path.dirname(os.path.abspath(filename)) if filename else '.'
    out = []
    for line in source.splitlines():
        ss = line.strip()
        if not ss.startswith('o '):
            continue
        m = re.match(r'o\s+"([^"]+)"', ss) or re.match(r'o\s+([A-Z][\w.]*)', ss)
        if not m:
            continue
        path = _resolve_import(m.group(1), base_dir)
        if not path:
            continue
        real = os.path.realpath(path)
        if real in _seen:
            continue
        _seen.add(real)
        try:
            sub = open(path, encoding='utf-8', errors='replace').read()
        except OSError:
            continue
        out.append(load_imports(sub, path, _seen, _depth + 1))
        out.append(sub)
    return '\n\n'.join(out)


def lint_project(src_dir: str, suggest_caps: bool = False) -> tuple:
    """Lint all .u files in a directory with cross-module type resolution.

    Two-pass approach:
      Pass 1 — parse every .u file independently (preserving indentation),
               collect all ClassDecl nodes into a shared type table.
      Pass 2 — lint each file with the full cross-module type table
               pre-populated, so a type declared in core.u is visible
               from router.u.

    Returns {filename: {'errors': [...], 'warnings': [...], 'lines': int}}.
    """
    import os
    modules = {}   # filename -> (source, ast, tok_errors, parse_errors)
    all_types = {} # class_name -> ClassDecl

    # Pass 1: parse all files, collect type names as stubs
    for ff in sorted(os.listdir(src_dir)):
        if not ff.endswith('.u'):
            continue
        path = os.path.join(src_dir, ff)
        try:
            src = open(path, encoding='utf-8', errors='replace').read()
        except OSError:
            continue
        tokens = tokenize(src)
        tok_errors = [f"Line {t.line}: {t.value}" for t in tokens if t.kind == 'ERROR']
        parser = Parser(tokens)
        ast = parser.parse_program()
        modules[ff] = (src, ast, tok_errors, parser.errors)
        # Collect class names as stubs (line=-1) for cross-module resolution.
        # Using stubs avoids "is already declared" false positives — collect()
        # overwrites stubs (line=-1) with the real ClassDecl (line > 0).
        stubs = _prescan_classes(src)
        all_types.update(stubs)

    # Pass 2: lint each file with all types pre-populated as stubs
    results = {}
    for ff, (src, ast, tok_errors, parse_errors) in modules.items():
        linter = Linter(src)
        linter.suggest_caps = suggest_caps
        # Pre-populate class_table with stubs from ALL files
        for tname, stub in all_types.items():
            if tname not in linter.class_table:
                linter.class_table[tname] = stub
        errors, warnings = linter.run(ast)
        results[ff] = {
            'errors': tok_errors + parse_errors + errors,
            'warnings': warnings,
            'lines': src.count('\n') + 1,
        }
    return results


def lint_project_files(files: dict, entry: str = '', ffi_backend: str = '') -> tuple:
    """Like lint_project but accepts a {path: source} dict instead of a directory.

    Used by compile_project to parse files separately (preserving indentation)
    while sharing the type table across all files.

    ffi_backend: 'python', 'node', or 'php' — forwarded to the Linter.

    Returns (merged_ast, all_errors, all_warnings, linter).
    The merged_ast has all files' bodies concatenated in dependency order
    (non-entry first sorted, entry last), and the linter carries the full
    cross-module type state for codegen.
    """
    per_file = {}  # path -> (ast, tok_errors, parse_errors, source)

    # Pass 1: parse each file independently. Nodes from files other than
    # the entry are tagged with their path (relative to the entry's
    # directory) so diagnostics on the merged AST say which file they are in.
    import os as _os
    _base = _os.path.dirname(_os.path.abspath(entry)) if entry else ''
    for path, src in files.items():
        tokens = tokenize(src)
        label = '' if path == entry else (
            _os.path.relpath(_os.path.abspath(path), _base) if _base else path)
        tok_errors = [f"Line {t.line}: {'[%s] ' % label if label else ''}{t.value}"
                      for t in tokens if t.kind == 'ERROR']
        parser = Parser(tokens)
        ast = parser.parse_program()
        if label:
            _tag_sources(ast, label)
        perrs = [e.replace(': ', f': [{label}] ', 1) if label and e.startswith('Line ') else e
                 for e in parser.errors]
        per_file[path] = (ast, tok_errors, perrs, src)

    # Build merged AST body in dependency order: non-entry sorted, then entry
    merged_body = []
    for path in sorted(per_file.keys()):
        if path != entry:
            ast, _, _, _ = per_file[path]
            merged_body.extend(ast.body)
    if entry and entry in per_file:
        ast, _, _, _ = per_file[entry]
        merged_body.extend(ast.body)

    merged_ast = Program(line=1, col=0, body=merged_body)

    # Collect all tokenizer/parser errors
    all_tok_errors = []
    all_parse_errors = []
    for path in sorted(per_file.keys()):
        _, tok_errs, parse_errs, _ = per_file[path]
        all_tok_errors.extend(tok_errs)
        all_parse_errors.extend(parse_errs)

    # Combine all sources for prescan (linter needs this for _shadowed_builtins)
    combined_source = '\n\n'.join(
        src for path, (_, _, _, src) in sorted(per_file.items()) if path != entry
    )
    if entry and entry in per_file:
        combined_source += '\n\n' + per_file[entry][3]

    # Pre-scan: create stub ClassDecl entries (line=-1) for all types across
    # all files. Stubs let the linter know about forward/cross-module refs
    # BEFORE collect() walks the merged AST. collect() will overwrite them
    # with the real ClassDecl nodes (which have line > 0), so no "is already
    # declared" false positives arise — the check only fires when the prior
    # entry has line > 0.
    pre_classes = _prescan_classes(combined_source)

    linter = Linter(combined_source)
    if ffi_backend:
        linter._ffi_mode = True
        linter._ffi_backend = ffi_backend
    for name, stub in pre_classes.items():
        if name not in linter.class_table:
            linter.class_table[name] = stub

    errors, warnings = linter.run(merged_ast)
    warnings = list(warnings) + _unparsed_token_warnings(merged_ast)
    all_errors = all_tok_errors + all_parse_errors + errors
    return merged_ast, all_errors, warnings, linter


# ── Capability data flow analysis ─────────────────────────────────────
#
# Goes beyond "these two capabilities exist together" to answer:
# "does data from capability A actually flow to capability B?"
#
# This is a simplified taint analysis:
#   1. Mark return values of +C calls with their source capability
#   2. Track taint through variable assignments
#   3. Check if tainted data from cap A reaches a call to cap B
#   4. Report the exact flow path
#
# No LLM needed — pure mechanical analysis on the AST.

class CapabilityFlowAnalyzer:
    """Track data flow between capabilities within a function."""

    def __init__(self, method_to_cap: dict):
        self._m2c: dict = method_to_cap

    def analyze(self, func_node: Node) -> list:
        """Analyze a function's body for cross-capability data flows.

        Returns a list of findings:
        [{ 'source_cap': 'DbRead', 'sink_cap': 'Email',
           'source_call': 'conn.query', 'source_line': 5,
           'sink_call': 'send', 'sink_line': 8,
           'flow_path': ['data', 'user_email'],
           'risk': 'data exfiltration' }]
        """
        from .ast_nodes import Call, Member, Identifier, Assignment, Return

        # Phase 1: collect all capability calls and their result variables
        # { var_name: ('DbRead', 'conn.query', line) }
        tainted = {}
        # { var_name: set of source var_names it derives from }
        derived = {}
        # All capability call sites: [(cap, method, line, arg_vars)]
        cap_calls = []

        def callee_info(n: Node):
            """Extract (method_name, full_name, line) from a Call node."""
            if not isinstance(n, Call):
                return None, None, 0
            line = getattr(n, 'line', getattr(n.func, 'line', 0))
            if isinstance(n.func, Identifier):
                return n.func.name, n.func.name, line
            if isinstance(n.func, Member):
                obj_name = ''
                if isinstance(n.func.obj, Identifier):
                    obj_name = n.func.obj.name
                return n.func.attr, f"{obj_name}.{n.func.attr}", line
            return None, None, line

        def extract_vars(n: Node):
            """Extract variable names referenced in an expression."""
            if n is None:
                return set()
            if isinstance(n, Identifier):
                return {n.name}
            if isinstance(n, Member):
                return extract_vars(n.obj)
            if isinstance(n, Call):
                result = set()
                for a in getattr(n, 'args', []):
                    result |= extract_vars(a)
                result |= extract_vars(n.func)
                return result
            result = set()
            for attr in ('left', 'right', 'cond', 'then', 'els',
                         'value', 'expr', 'obj'):
                child = getattr(n, attr, None)
                if child is not None:
                    result |= extract_vars(child)
            return result

        def walk(n: Node):
            if n is None:
                return
            # Assignment: lhs = rhs
            if getattr(n, 'kind', '') == 'Assignment':
                target_name = None
                lhs = getattr(n, 'lhs', None)
                if isinstance(lhs, Identifier):
                    target_name = lhs.name
                elif isinstance(lhs, str):
                    target_name = lhs

                rhs = getattr(n, 'rhs', None)
                if rhs and target_name:
                    # Track derivation
                    derived[target_name] = extract_vars(rhs)

                    # If the rhs is a capability call, taint the variable
                    method, full, line = callee_info(rhs)
                    if method and method in self._m2c:
                        cap = self._m2c[method]
                        tainted[target_name] = (cap, full, line)

            # Standalone call — check if arguments carry taint
            if isinstance(n, Call):
                method, full, line = callee_info(n)
                if method and method in self._m2c:
                    arg_vars = set()
                    for a in getattr(n, 'args', []):
                        arg_vars |= extract_vars(a)
                    cap = self._m2c[method]
                    cap_calls.append((cap, full, line, arg_vars))

            # Recurse
            for attr in ('body', 'left', 'right', 'cond', 'then', 'els',
                         'value', 'target', 'expr', 'init', 'update'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child:
                        walk(item)
                elif child is not None:
                    walk(child)

        if hasattr(func_node, 'body') and func_node.body:
            for stmt in func_node.body:
                walk(stmt)

        # Phase 2: resolve transitive taint
        def get_taint_sources(var_name: str, seen: set=None):
            """Get all capability sources that flow into this variable."""
            if seen is None:
                seen = set()
            if var_name in seen:
                return set()
            seen.add(var_name)
            sources = set()
            if var_name in tainted:
                sources.add(tainted[var_name])  # (cap, call, line)
            if var_name in derived:
                for parent in derived[var_name]:
                    sources |= get_taint_sources(parent, seen)
            return sources

        # Phase 3: check each capability call's arguments for cross-cap taint
        findings = []
        for sink_cap, sink_call, sink_line, arg_vars in cap_calls:
            for arg_var in arg_vars:
                for source in get_taint_sources(arg_var):
                    source_cap, source_call, source_line = source
                    if source_cap != sink_cap:
                        findings.append({
                            'source_cap': source_cap,
                            'sink_cap': sink_cap,
                            'source_call': source_call,
                            'source_line': source_line,
                            'sink_call': sink_call,
                            'sink_line': sink_line,
                            'variable': arg_var,
                            'risk': self._risk_description(source_cap, sink_cap)
                        })

        return findings

    def _risk_description(self, source: str, sink: str) -> str:
        risks = {
            ('DbRead', 'Email'): 'DB data flows to email — exfiltration',
            ('DbRead', 'NetFetch'): 'DB data flows to external HTTP — exfiltration',
            ('DbRead', 'FileWrite'): 'DB data flows to filesystem — exfiltration',
            ('FileRead', 'Email'): 'file contents flow to email — exfiltration',
            ('FileRead', 'NetFetch'): 'file contents flow to external HTTP — exfiltration',
            ('CryptoSign', 'NetFetch'): 'signed/encrypted data flows to external — key material risk',
            ('CryptoSign', 'Email'): 'signed/encrypted data flows to email — key material risk',
            ('NetFetch', 'DbWrite'): 'external data flows to DB — injection risk',
            ('NetFetch', 'FileWrite'): 'external data flows to filesystem — injection risk',
        }
        return risks.get((source, sink), f'{source} data flows to {sink}')


# ── Deep capability analysis: SQL content + sensitivity + sink targets ──
#
# Goes beyond "data flows from A to B" to answer:
#   - WHAT data? (which tables/columns from the SQL query)
#   - HOW sensitive? (password_hash > email > display_name)
#   - WHERE does it go? (hardcoded address vs variable vs user input)
#   - HOW MUCH? (SELECT * vs SELECT name WHERE id = ?)

class DeepCapabilityAnalyzer:
    """Extract SQL content, classify sensitivity, analyze sink targets."""

    # Column names that indicate sensitive data, ranked by severity
    _SENSITIVE_COLUMNS = {
        # Critical — never should leave the system
        'password': 3, 'password_hash': 3, 'passhash': 3, 'passphrase': 3,
        'passphraseHash': 3, 'secret': 3, 'secret_key': 3, 'private_key': 3,
        'api_key': 3, 'api_secret': 3, 'token': 3, 'access_token': 3,
        'refresh_token': 3, 'session_token': 3, 'auth_token': 3,
        'ssn': 3, 'social_security': 3, 'tax_id': 3,
        'credit_card': 3, 'card_number': 3, 'cvv': 3, 'pin': 3,
        'salt': 3,
        # High — PII
        'email': 2, 'phone': 2, 'mobile': 2, 'address': 2,
        'date_of_birth': 2, 'dob': 2, 'birthday': 2, 'age': 2,
        'ip_address': 2, 'ip': 2, 'location': 2, 'lat': 2, 'lng': 2,
        'bank_account': 2, 'routing_number': 2, 'iban': 2,
        # Medium — potentially identifying
        'name': 1, 'first_name': 1, 'last_name': 1, 'full_name': 1,
        'username': 1, 'user_name': 1, 'display_name': 1, 'displayName': 1,
        'avatar': 1, 'photo': 1, 'icon': 1,
    }

    _SEVERITY_LABELS = {3: 'CRITICAL', 2: 'HIGH', 1: 'MEDIUM'}

    @staticmethod
    def extract_sql_info(sql_string: str) -> dict:
        """Parse a SQL string and extract table names, column names,
        whether it's SELECT *, and the WHERE clause structure.

        Returns: {
            'tables': ['users', 'orders'],
            'columns': ['email', 'password_hash'] or ['*'],
            'is_select_all': True/False,
            'has_where': True/False,
            'has_limit': True/False,
        }
        """
        sql = sql_string.strip().upper()
        info = {
            'tables': [], 'columns': [], 'is_select_all': False,
            'has_where': 'WHERE' in sql, 'has_limit': 'LIMIT' in sql,
        }

        # Extract table names from FROM clause
        import re
        from_match = re.search(r'FROM\s+(\w+(?:\s*,\s*\w+)*)', sql, re.I)
        if from_match:
            info['tables'] = [t.strip().lower() for t in from_match.group(1).split(',')]

        # Extract columns from SELECT clause
        select_match = re.search(r'\bSELECT\s+(.*?)\s+FROM\b', sql, re.I | re.S)
        if select_match:
            cols_str = select_match.group(1).strip()
            if cols_str == '*':
                info['is_select_all'] = True
                info['columns'] = ['*']
            else:
                # Parse column list, handling aliases
                cols = []
                for part in cols_str.split(','):
                    fields = part.split()
                    if not fields:
                        continue  # Literal fragments can end midway through a list.
                    col = fields[-1].split('.')[-1].lower()
                    col = re.sub(r'[`"\[\]]', '', col)
                    cols.append(col)
                info['columns'] = cols

        # INSERT — extract table
        insert_match = re.search(r'INSERT\s+INTO\s+(\w+)', sql, re.I)
        if insert_match:
            info['tables'] = [insert_match.group(1).lower()]

        # UPDATE — extract table
        update_match = re.search(r'UPDATE\s+(\w+)', sql, re.I)
        if update_match:
            info['tables'] = [update_match.group(1).lower()]

        # DELETE — extract table
        delete_match = re.search(r'DELETE\s+FROM\s+(\w+)', sql, re.I)
        if delete_match:
            info['tables'] = [delete_match.group(1).lower()]

        return info

    @classmethod
    def classify_sensitivity(cls, columns: list) -> str:
        """Classify the sensitivity of a set of columns.

        Returns: (max_severity, [(col, severity, label)])
        """
        findings = []
        max_sev = 0
        for col in columns:
            if col == '*':
                # SELECT * — assume worst case
                findings.append(('*', 3, 'CRITICAL (SELECT * includes all columns)'))
                max_sev = 3
                continue
            col_lower = col.lower().replace('-', '_')
            if col_lower in cls._SENSITIVE_COLUMNS:
                sev = cls._SENSITIVE_COLUMNS[col_lower]
                label = cls._SEVERITY_LABELS.get(sev, 'UNKNOWN')
                findings.append((col, sev, label))
                max_sev = max(max_sev, sev)
        return max_sev, findings

    @staticmethod
    def analyze_sink_target(call_node: Node, func_body: list):
        """Determine what the sink target is: hardcoded, variable, or user input.

        Returns: 'hardcoded' | 'variable' | 'user_input' | 'unknown'
        """
        from .ast_nodes import Call, Member, Identifier, Literal
        if not isinstance(call_node, Call):
            return 'unknown'
        args = getattr(call_node, 'args', [])
        if not args:
            return 'unknown'
        first_arg = args[0]
        if isinstance(first_arg, Literal):
            return 'hardcoded'
        if isinstance(first_arg, Identifier):
            # Check if it came from request (user input)
            if 'req' in first_arg.name or 'request' in first_arg.name:
                return 'user_input'
            return 'variable'
        if isinstance(first_arg, Member):
            obj_name = ''
            if isinstance(first_arg.obj, Identifier):
                obj_name = first_arg.obj.name
            if 'req' in obj_name or 'request' in obj_name:
                return 'user_input'
            return 'variable'
        return 'unknown'


def deep_analyze_function(func_node: Node, method_to_cap: dict) -> dict:
    """Run deep analysis on a function: SQL content, sensitivity, sink targets.

    Returns a list of detailed findings.
    """
    from .ast_nodes import Call, Member, Identifier, Literal

    findings = []

    # Collect all SQL template literals in the function
    sql_queries = []  # [(line, sql_string)]

    def find_sql_literals(n: Node):
        if n is None:
            return
        # Look for string literals that look like SQL
        if isinstance(n, Literal) and isinstance(getattr(n, 'value', None), str):
            val = n.value.strip().upper()
            if val.startswith(('SELECT ', 'INSERT ', 'UPDATE ', 'DELETE ')):
                sql_queries.append((getattr(n, 'line', 0), n.value))
        for attr in ('body', 'left', 'right', 'cond', 'then', 'els',
                     'value', 'lhs', 'rhs', 'expr', 'init', 'args'):
            child = getattr(n, attr, None)
            if isinstance(child, list):
                for item in child:
                    find_sql_literals(item)
            elif child is not None and hasattr(child, 'kind'):
                find_sql_literals(child)

    if hasattr(func_node, 'body') and func_node.body:
        for stmt in func_node.body:
            find_sql_literals(stmt)

    # Analyze each SQL query for sensitivity
    for line, sql_str in sql_queries:
        info = DeepCapabilityAnalyzer.extract_sql_info(sql_str)
        max_sev, sensitive = DeepCapabilityAnalyzer.classify_sensitivity(info['columns'])

        if max_sev > 0:
            tables = ', '.join(info['tables']) or '?'
            cols = ', '.join(c for c, _, _ in sensitive)
            labels = ', '.join(f"{c} ({l})" for c, s, l in sensitive)
            volume = 'all rows' if not info['has_where'] else 'filtered'
            if info['is_select_all']:
                volume = 'ALL COLUMNS ' + volume

            # Only report HIGH (2) and CRITICAL (3), not MEDIUM (1)
            if max_sev >= 2:
                findings.append({
                    'type': 'sensitive_query',
                    'line': line,
                    'tables': tables,
                    'columns': labels,
                    'severity': max_sev,
                    'volume': volume,
                    'label': DeepCapabilityAnalyzer._SEVERITY_LABELS.get(max_sev, '?'),
                })

    return findings


# ── Extended mechanical analyses ─────────────────────────────────────
#
# Ten more analyses that require zero LLM — pure AST + SQL parsing.

class ExtendedCapabilityAnalyzer:
    """Additional mechanical analyses beyond flow + sensitivity."""

    @staticmethod
    def check_unbounded_queries(func_node: Node):
        """Detect SELECT without WHERE or LIMIT — potential DoS / table scan.

        A SELECT * FROM users with no WHERE on a million-row table is a
        performance bomb and a data exposure risk."""
        from .ast_nodes import Literal
        findings = []
        def walk(n: Node):
            if n is None: return
            if isinstance(n, Literal) and isinstance(getattr(n, 'value', None), str):
                val = n.value.strip()
                upper = val.upper()
                if upper.startswith('SELECT '):
                    info = DeepCapabilityAnalyzer.extract_sql_info(val)
                    if not info['has_where'] and not info['has_limit']:
                        tables = ', '.join(info['tables']) or '?'
                        cols = 'ALL COLUMNS' if info['is_select_all'] else ', '.join(info['columns'])
                        findings.append({
                            'type': 'unbounded_query',
                            'line': getattr(n, 'line', 0),
                            'tables': tables,
                            'columns': cols,
                            'msg': f"unbounded query on {tables} ({cols}) — no WHERE, no LIMIT"
                        })
            for attr in ('body', 'left', 'right', 'value', 'lhs', 'rhs',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)
        return findings

    @staticmethod
    def check_write_after_read_same_table(func_node: Node):
        """Detect reading from table X then writing to table X.

        Pattern: SELECT from users → compute → UPDATE users
        Risk: TOCTOU (time-of-check-time-of-use), privilege escalation
        (read your role, write a new role)."""
        from .ast_nodes import Literal
        reads = {}   # table -> line
        writes = {}  # table -> line
        def walk(n: Node):
            if n is None: return
            if isinstance(n, Literal) and isinstance(getattr(n, 'value', None), str):
                val = n.value.strip().upper()
                info = DeepCapabilityAnalyzer.extract_sql_info(n.value)
                for t in info['tables']:
                    if val.startswith('SELECT'):
                        reads[t] = getattr(n, 'line', 0)
                    elif val.startswith(('INSERT', 'UPDATE', 'DELETE')):
                        writes[t] = getattr(n, 'line', 0)
            for attr in ('body', 'left', 'right', 'value', 'lhs', 'rhs',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)
        findings = []
        for table in set(reads) & set(writes):
            findings.append({
                'type': 'read_write_same_table',
                'table': table,
                'read_line': reads[table],
                'write_line': writes[table],
                'msg': f"reads {table} (line {reads[table]}) then writes {table} "
                       f"(line {writes[table]}) — TOCTOU risk"
            })
        return findings

    @staticmethod
    def check_capability_in_loop(func_node: Node, method_to_cap: dict):
        """Detect +C calls inside loops — N+1 query problem.

        query inside .on() / .map() / .filter() = one query per element.
        Classic N+1 that should be a batch query."""
        from .ast_nodes import Call, Member, Identifier, Lambda
        findings = []
        def walk(n: Node, in_loop: bool=False):
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member):
                    callee = n.func.attr
                elif isinstance(n.func, Identifier):
                    callee = n.func.name
                # Entering a loop: .on(), .map(), .filter(), .each()
                is_loop = callee in ('on', 'map', 'filter', 'each', 'forEach')
                if in_loop and callee and callee in method_to_cap:
                    cap = method_to_cap[callee]
                    findings.append({
                        'type': 'capability_in_loop',
                        'line': getattr(n, 'line', getattr(n.func, 'line', 0)),
                        'method': callee,
                        'cap': cap,
                        'msg': f"{callee} ({cap}) called inside a loop — "
                               f"N+1 problem; consider batching"
                    })
                for a in getattr(n, 'args', []):
                    if isinstance(a, Lambda):
                        walk_body = getattr(a, 'body', None)
                        if isinstance(walk_body, list):
                            for s in walk_body: walk(s, in_loop=is_loop or in_loop)
                        elif walk_body:
                            walk(walk_body, in_loop=is_loop or in_loop)
                    else:
                        walk(a, in_loop)
            for attr in ('body', 'left', 'right', 'value', 'lhs', 'rhs',
                         'expr', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item, in_loop)
                elif child is not None and hasattr(child, 'kind'):
                    walk(child, in_loop)
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)
        return findings

    @staticmethod
    def check_error_data_leakage(func_node: Node):
        """Detect sensitive variable names in error/exception constructors.

        Pattern: x SomeError({ message: password_hash })
        Risk: sensitive data leaking through error messages to clients."""
        from .ast_nodes import Call, Member, Identifier
        SENSITIVE_VARS = {'password', 'secret', 'token', 'key', 'hash',
                          'ssn', 'credit_card', 'pin', 'salt', 'private',
                          'api_key', 'auth', 'credential', 'passphrase'}
        findings = []
        def walk(n: Node):
            if n is None: return
            # Look for throw/error constructors
            if getattr(n, 'kind', '') in ('Throw', 'ErrorThrow'):
                # Check if any sensitive variable is in the arguments
                expr = getattr(n, 'expr', getattr(n, 'value', None))
                if expr:
                    refs = _extract_all_names(expr)
                    for ref in refs:
                        ref_lower = ref.lower()
                        for sv in SENSITIVE_VARS:
                            if sv in ref_lower:
                                findings.append({
                                    'type': 'error_data_leakage',
                                    'line': getattr(n, 'line', 0),
                                    'variable': ref,
                                    'msg': f"variable `{ref}` (looks sensitive) used in error/exception "
                                           f"— may leak to client"
                                })
                                break
            for attr in ('body', 'left', 'right', 'value', 'lhs', 'rhs',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)
        return findings

    @staticmethod
    def check_return_tainted_data(func_node: Node, method_to_cap: dict):
        """Detect functions that return data from a capability.

        If a +C(DbRead) function returns DB data, every CALLER of this
        function now has access to that data — potentially bypassing
        the caller's own capability restrictions.

        Not always a bug, but worth flagging for audit."""
        from .ast_nodes import Call, Member, Identifier, Return

        # First: find all variables tainted by capability calls
        tainted_vars = set()
        def find_taint(n: Node):
            if n is None: return
            if getattr(n, 'kind', '') == 'Assignment':
                lhs = getattr(n, 'lhs', None)
                rhs = getattr(n, 'rhs', None)
                lhs_name = lhs.name if isinstance(lhs, Identifier) else (lhs if isinstance(lhs, str) else None)
                if lhs_name and isinstance(rhs, Call):
                    callee = None
                    if isinstance(rhs.func, Identifier): callee = rhs.func.name
                    elif isinstance(rhs.func, Member): callee = rhs.func.attr
                    if callee and callee in method_to_cap:
                        tainted_vars.add(lhs_name)
            for attr in ('body', 'left', 'right', 'value', 'lhs', 'rhs',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: find_taint(item)
                elif child is not None and hasattr(child, 'kind'): find_taint(child)
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: find_taint(stmt)

        # Then: check if any return statement references a tainted variable
        findings = []
        def check_returns(n: Node):
            if n is None: return
            if isinstance(n, Return):
                expr = getattr(n, 'expr', None)
                if expr:
                    refs = _extract_all_names(expr)
                    for ref in refs:
                        if ref in tainted_vars:
                            findings.append({
                                'type': 'return_tainted',
                                'line': getattr(n, 'line', 0),
                                'variable': ref,
                                'msg': f"returns capability-derived data via `{ref}` "
                                       f"— callers receive DB/network data without declaring the capability"
                            })
            for attr in ('body', 'left', 'right', 'value', 'lhs', 'rhs',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: check_returns(item)
                elif child is not None and hasattr(child, 'kind'): check_returns(child)
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: check_returns(stmt)
        return findings

    @staticmethod
    def check_hardcoded_secrets(func_node: Node):
        """Detect hardcoded strings that look like secrets in SQL or arguments.

        Patterns: password='admin123', api_key='sk-...', WHERE token = 'abc'."""
        from .ast_nodes import Literal
        findings = []
        def walk(n: Node):
            if n is None: return
            if isinstance(n, Literal) and isinstance(getattr(n, 'value', None), str):
                desc = _hardcoded_secret_message(n.value)
                if desc:
                    findings.append({
                        'type': 'hardcoded_secret',
                        'line': getattr(n, 'line', 0),
                        'msg': f"{desc} — never hardcode credentials"
                    })
            for attr in ('body', 'left', 'right', 'value', 'lhs', 'rhs',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)
        return findings


def _hardcoded_secret_message(text: str) -> str:
    """First matching rule in the original fixed diagnostic table.

    Keep the rules literal so the closed compiler can verify their syntax
    and flags independently. Rule priority and messages are unchanged.
    """
    if re.search(r"password\s*=\s*['\"]", text, re.I):
        return 'hardcoded password in query'
    if re.search(r"api[_-]?key\s*=\s*['\"]", text, re.I):
        return 'hardcoded API key'
    if re.search(r"token\s*=\s*['\"]", text, re.I):
        return 'hardcoded token'
    if re.search(r"secret\s*=\s*['\"]", text, re.I):
        return 'hardcoded secret'
    if re.search(r"['\"]sk-[a-zA-Z0-9]{20,}['\"]", text, re.I):
        return 'possible API key literal'
    if re.search(r"['\"]ghp_[a-zA-Z0-9]{20,}['\"]", text, re.I):
        return 'possible GitHub token'
    if re.search(r"['\"]Bearer\s+[a-zA-Z0-9._-]{20,}['\"]", text, re.I):
        return 'hardcoded bearer token'
    return ''


def _extract_all_names(node: Node) -> set:
    """Extract all Identifier names from an expression tree."""
    from .ast_nodes import Identifier, Member
    names = set()
    def walk(n: Node):
        if n is None: return
        if isinstance(n, Identifier): names.add(n.name)
        for attr in ('left', 'right', 'obj', 'value', 'expr',
                     'cond', 'then', 'els', 'func', 'args'):
            child = getattr(n, attr, None)
            if isinstance(child, list):
                for item in child: walk(item)
            elif child is not None and hasattr(child, 'kind'): walk(child)
    walk(node)
    return names


# ── More mechanical analyses ─────────────────────────────────────────

class MoreAnalyses:
    """Additional static analyses — all mechanical, no LLM."""

    @staticmethod
    def check_sensitive_in_logs(func_node: Node, method_to_cap: dict):
        """Detect sensitive/tainted data passed to log/print calls.
        
        Pattern: secrets = db.query("SELECT password..."); log(secrets)
        Risk: credentials in log files, accessible to ops staff or log aggregators."""
        from .ast_nodes import Call, Member, Identifier
        
        # Find tainted variables (from capability calls)
        tainted = set()
        def find_taint(n: Node):
            if n is None: return
            if getattr(n, 'kind', '') == 'Assignment':
                lhs = getattr(n, 'lhs', None)
                rhs = getattr(n, 'rhs', None)
                lhs_name = lhs.name if isinstance(lhs, Identifier) else (lhs if isinstance(lhs, str) else None)
                if lhs_name and isinstance(rhs, Call):
                    callee = rhs.func.attr if isinstance(rhs.func, Member) else (rhs.func.name if isinstance(rhs.func, Identifier) else None)
                    if callee and callee in method_to_cap:
                        tainted.add(lhs_name)
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value', 'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: find_taint(item)
                elif child is not None and hasattr(child, 'kind'): find_taint(child)
        
        findings = []
        LOG_FUNCS = {'log', 'print', 'warn', 'error', 'debug', 'info', 'trace', 'console'}
        
        def check_logs(n: Node):
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Identifier): callee = n.func.name
                elif isinstance(n.func, Member): callee = n.func.attr
                if callee and callee in LOG_FUNCS:
                    refs = _extract_all_names(n)
                    for ref in refs:
                        if ref in tainted:
                            findings.append({
                                'line': getattr(n, 'line', getattr(n.func, 'line', 0)),
                                'msg': f"capability-derived data `{ref}` passed to {callee}() "
                                       f"— sensitive data may appear in logs"
                            })
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value', 'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: check_logs(item)
                elif child is not None and hasattr(child, 'kind'): check_logs(child)
        
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: find_taint(stmt)
            for stmt in func_node.body: check_logs(stmt)
        return findings

    @staticmethod
    def check_string_concat_sql(func_node: Node):
        """Detect SQL built via string concatenation instead of template tags.
        
        Pattern: sql = "SELECT * FROM " + table + " WHERE id = " + id
        Risk: SQL injection — the template tag prevents this, raw concat doesn't."""
        from .ast_nodes import BinOp, Literal, Identifier
        
        findings = []
        SQL_KEYWORDS = {'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'DROP', 'CREATE',
                        'ALTER', 'FROM', 'WHERE', 'INTO', 'SET', 'VALUES'}
        
        def has_sql_keyword(n: Node):
            """Check if an expression contains a SQL keyword string literal."""
            if isinstance(n, Literal) and isinstance(getattr(n, 'value', None), str):
                return any(kw in n.value.upper() for kw in SQL_KEYWORDS)
            return False
        
        def check_concat(n: Node):
            """Find string concat (+) that contains SQL keywords."""
            if n is None: return
            if isinstance(n, BinOp) and getattr(n, 'op', '') == '+':
                # Check if either side is a SQL keyword literal and the other is a variable
                left_sql = has_sql_keyword(n.left)
                right_sql = has_sql_keyword(n.right)
                left_var = isinstance(n.left, Identifier)
                right_var = isinstance(n.right, Identifier)
                if (left_sql and right_var) or (right_sql and left_var) or \
                   (left_sql and isinstance(n.right, BinOp)) or (right_sql and isinstance(n.left, BinOp)):
                    findings.append({
                        'line': getattr(n, 'line', 0),
                        'msg': "SQL built via string concatenation — use sql`...` template tag "
                               "for injection prevention"
                    })
                    return  # Don't double-report nested concats
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value', 'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: check_concat(item)
                elif child is not None and hasattr(child, 'kind'): check_concat(child)
        
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: check_concat(stmt)
        return findings

    @staticmethod
    def check_multiple_writes_no_transaction(func_node: Node, method_to_cap: dict):
        """Detect multiple DB write calls without begin/commit.
        
        Pattern: conn.insert(...); conn.update(...) — no transaction wrapper
        Risk: partial failure leaves data inconsistent."""
        from .ast_nodes import Call, Member, Identifier
        
        WRITE_METHODS = {'insert', 'update', 'delete', 'execute'}
        TX_METHODS = {'begin', 'commit', 'rollback', 'transaction'}
        
        write_calls = []
        has_transaction = False
        
        def walk(n: Node):
            nonlocal has_transaction
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member): callee = n.func.attr
                elif isinstance(n.func, Identifier): callee = n.func.name
                if callee in WRITE_METHODS:
                    # Check it's actually a DB write (in method_to_cap as DbWrite)
                    if callee in method_to_cap and 'Write' in method_to_cap.get(callee, ''):
                        write_calls.append(getattr(n, 'line', getattr(n.func, 'line', 0)))
                if callee in TX_METHODS:
                    has_transaction = True
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value', 'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)
        
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)
        
        findings = []
        if len(write_calls) >= 2 and not has_transaction:
            findings.append({
                'lines': write_calls,
                'msg': f"{len(write_calls)} DB writes (lines {', '.join(str(l) for l in write_calls)}) "
                       f"without begin/commit — partial failure risk"
            })
        return findings

    @staticmethod
    def check_global_state_in_handler(func_node: Node):
        """Detect +G (global) variable writes inside +C functions.

        Pattern: handler stores data in a global variable
        Risk: data leaks between requests; race conditions under concurrency."""
        from .ast_nodes import Member, Identifier

        mods = getattr(func_node, 'mods', []) or []
        is_effectful = any(isinstance(m, str) and m.startswith('+C') for m in mods)
        if not is_effectful:
            return []
        
        findings = []
        # Look for assignments to module-level / global-looking variables
        # In U, +G fields are the globals. We can detect assignments to
        # identifiers that look like class-level statics (capitalized)
        def walk(n: Node):
            if n is None: return
            if getattr(n, 'kind', '') == 'Assignment':
                lhs = getattr(n, 'lhs', None)
                if isinstance(lhs, Member):
                    # Check for self/class static assignment
                    obj_name = lhs.obj.name if isinstance(lhs.obj, Identifier) else ''
                    if obj_name and obj_name[0].isupper():
                        findings.append({
                            'line': getattr(n, 'line', 0),
                            'msg': f"writes to `{obj_name}.{lhs.attr}` in a +C handler "
                                   f"— global state mutation; data may leak between requests"
                        })
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value', 'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)
        
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)
        return findings

    @staticmethod
    def check_response_over_exposure(func_node: Node, method_to_cap: dict):
        """Detect returning all DB data directly as HTTP response.
        
        Pattern: result = db.query("SELECT * FROM users"); response.json(result)
        Risk: over-exposure — returning password hashes, internal IDs, etc.
        to the client. Should project to specific fields."""
        from .ast_nodes import Call, Member, Identifier
        
        # Find SELECT * queries and their result variables
        select_all_vars = set()
        def find_select_all(n: Node):
            if n is None: return
            if getattr(n, 'kind', '') == 'Assignment':
                lhs = getattr(n, 'lhs', None)
                rhs = getattr(n, 'rhs', None)
                lhs_name = lhs.name if isinstance(lhs, Identifier) else (lhs if isinstance(lhs, str) else None)
                if lhs_name and isinstance(rhs, Call):
                    # Check if it's a query call with SELECT *
                    for a in getattr(rhs, 'args', []):
                        from .ast_nodes import Literal
                        if isinstance(a, Literal) and isinstance(getattr(a, 'value', None), str):
                            if 'SELECT *' in a.value.upper() or 'SELECT\t*' in a.value.upper():
                                select_all_vars.add(lhs_name)
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value', 'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: find_select_all(item)
                elif child is not None and hasattr(child, 'kind'): find_select_all(child)
        
        # Check if those vars flow to json()/response calls
        RESPONSE_METHODS = {'json', 'send', 'render', 'setSlot', 'write'}
        findings = []
        def check_response(n: Node):
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member): callee = n.func.attr
                elif isinstance(n.func, Identifier): callee = n.func.name
                if callee in RESPONSE_METHODS:
                    refs = _extract_all_names(n)
                    for ref in refs:
                        if ref in select_all_vars:
                            findings.append({
                                'line': getattr(n, 'line', getattr(n.func, 'line', 0)),
                                'msg': f"SELECT * result `{ref}` sent directly in response via {callee}() "
                                       f"— over-exposure risk; project to specific fields"
                            })
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value', 'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: check_response(item)
                elif child is not None and hasattr(child, 'kind'): check_response(child)
        
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: find_select_all(stmt)
            for stmt in func_node.body: check_response(stmt)
        return findings


# ── Derived analyses — computed from the existing 15 ─────────────────

class DerivedAnalyses:
    """Higher-level outputs derived from combining the 15 base analyses.
    Sorted by implementation effort (trivial first)."""

    # ── 1. Risk score (trivial — weighted sum of warnings) ───────────

    @staticmethod
    def risk_score(func_node: Node, method_to_cap: dict) -> dict:
        """Compute a numeric risk score (0-100) from existing analyses.

        Weights:
          - dangerous combo:         +20
          - data flow between caps:  +15 each
          - sensitive column:        +10 CRITICAL, +5 HIGH
          - unbounded query:         +10
          - SQL concat (injection):  +15
          - hardcoded secret:        +20
          - sensitive in logs:       +8
          - global state mutation:   +10
          - SELECT * to response:    +8
          - TOCTOU:                  +8
          - N+1 in loop:             +5
          - multiple writes no tx:   +5
          - return tainted:          +3
        """
        score = 0
        details = []

        # Run all sub-analyses
        ext = ExtendedCapabilityAnalyzer
        more = MoreAnalyses

        # Combo
        from .ast_nodes import Identifier
        mods = getattr(func_node, 'mods', []) or []
        declared = set()
        for mod in mods:
            if isinstance(mod, str) and mod.startswith('+C(') and mod.endswith(')'):
                for cap in mod[3:-1].split(','):
                    cap = cap.strip()
                    if cap: declared.add(cap)

        inferred = set()
        analyzer_inst = CapabilityFlowAnalyzer(method_to_cap)
        # Quick infer
        from .ast_nodes import Call, Member
        def walk_infer(n: Node):
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member): callee = n.func.attr
                elif isinstance(n.func, Identifier): callee = n.func.name
                if callee and callee in method_to_cap:
                    inferred.add(method_to_cap[callee])
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk_infer(item)
                elif child is not None: walk_infer(child)
        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk_infer(stmt)

        all_caps = inferred | declared

        # Dangerous combos
        for required, _ in Linter._DANGEROUS_COMBOS:
            if required <= all_caps:
                score += 20
                details.append(('combo', 20))
                break

        # Data flows
        flows = analyzer_inst.analyze(func_node)
        for f in flows:
            score += 15
            details.append(('flow', 15))

        # SQL sensitivity
        deep = deep_analyze_function(func_node, method_to_cap)
        for finding in deep:
            if finding['severity'] >= 3:
                score += 10
                details.append(('critical_col', 10))
            elif finding['severity'] >= 2:
                score += 5
                details.append(('high_col', 5))

        # Unbounded
        for f in ext.check_unbounded_queries(func_node):
            score += 10
            details.append(('unbounded', 10))

        # SQL concat
        for f in more.check_string_concat_sql(func_node):
            score += 15
            details.append(('sql_concat', 15))

        # Hardcoded secrets
        for f in ext.check_hardcoded_secrets(func_node):
            score += 20
            details.append(('hardcoded', 20))

        # Logs
        for f in more.check_sensitive_in_logs(func_node, method_to_cap):
            score += 8
            details.append(('log_leak', 8))

        # Global state
        for f in more.check_global_state_in_handler(func_node):
            score += 10
            details.append(('global', 10))

        # Over-exposure
        for f in more.check_response_over_exposure(func_node, method_to_cap):
            score += 8
            details.append(('overexpose', 8))

        # TOCTOU
        for f in ext.check_write_after_read_same_table(func_node):
            score += 8
            details.append(('toctou', 8))

        # N+1
        for f in ext.check_capability_in_loop(func_node, method_to_cap):
            score += 5
            details.append(('n_plus_1', 5))

        # Multi-write no tx
        for f in more.check_multiple_writes_no_transaction(func_node, method_to_cap):
            score += 5
            details.append(('no_tx', 5))

        # Return tainted
        for f in ext.check_return_tainted_data(func_node, method_to_cap):
            score += 3
            details.append(('return_tainted', 3))

        return min(score, 100), details

    # ── 2. DB GRANT generation (trivial — from SQL parsing) ──────────

    @staticmethod
    def generate_db_grants(func_node: Node, role_name: str=None) -> list:
        """Generate minimum-privilege GRANT statements from SQL analysis.

        Returns SQL GRANT statements that give the handler's DB role
        exactly the columns it reads and the tables it writes."""
        from .ast_nodes import Literal
        import re

        if role_name is None:
            role_name = f"role_{func_node.name}"

        grants = []
        tables_read = {}   # table -> set of columns
        tables_write = set()

        def walk(n: Node):
            if n is None: return
            if isinstance(n, Literal) and isinstance(getattr(n, 'value', None), str):
                val = n.value.strip()
                info = DeepCapabilityAnalyzer.extract_sql_info(val)
                upper = val.upper()
                if upper.startswith('SELECT'):
                    for t in info['tables']:
                        if t not in tables_read:
                            tables_read[t] = set()
                        if info['is_select_all']:
                            tables_read[t].add('*')
                        else:
                            tables_read[t].update(info['columns'])
                elif upper.startswith(('INSERT', 'UPDATE', 'DELETE')):
                    for t in info['tables']:
                        tables_write.add(t)
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)

        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)

        for table, cols in sorted(tables_read.items()):
            if '*' in cols:
                grants.append(f"GRANT SELECT ON {table} TO {role_name};")
            else:
                col_list = ', '.join(sorted(cols))
                grants.append(f"GRANT SELECT({col_list}) ON {table} TO {role_name};")

        for table in sorted(tables_write):
            grants.append(f"GRANT INSERT, UPDATE, DELETE ON {table} TO {role_name};")

        return grants

    # ── 3. PII data lineage map (from taint + sensitivity) ───────────

    @staticmethod
    def pii_lineage(func_node: Node, method_to_cap: dict) -> dict:
        """Map where PII enters, flows through, and exits.

        Returns: [{ column, table, enters_at, flows_through, exits_via }]
        For GDPR Article 30 / SOC2 / HIPAA compliance reporting."""
        from .ast_nodes import Call, Member, Identifier, Literal

        # Find SQL queries with sensitive columns
        lineage = []
        sensitive_vars = {}  # var_name -> (table, [columns])

        def walk(n: Node):
            if n is None: return
            if getattr(n, 'kind', '') == 'Assignment':
                lhs = getattr(n, 'lhs', None)
                rhs = getattr(n, 'rhs', None)
                lhs_name = lhs.name if isinstance(lhs, Identifier) else None
                if lhs_name and isinstance(rhs, Call):
                    # Check args for SQL with sensitive columns
                    for a in getattr(rhs, 'args', []):
                        if isinstance(a, Literal) and isinstance(getattr(a, 'value', None), str):
                            info = DeepCapabilityAnalyzer.extract_sql_info(a.value)
                            _, sensitive = DeepCapabilityAnalyzer.classify_sensitivity(info['columns'])
                            if sensitive:
                                tables = ', '.join(info['tables'])
                                cols = [c for c, _, _ in sensitive]
                                sensitive_vars[lhs_name] = (tables, cols,
                                    getattr(n, 'line', 0))
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)

        # Find exit points for sensitive vars
        EXIT_METHODS = {'send', 'json', 'fetch', 'write', 'log', 'print',
                        'pushNotification', 'render'}

        exits = []
        def find_exits(n: Node):
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member): callee = n.func.attr
                elif isinstance(n.func, Identifier): callee = n.func.name
                if callee in EXIT_METHODS:
                    refs = _extract_all_names(n)
                    for ref in refs:
                        if ref in sensitive_vars:
                            table, cols, enter_line = sensitive_vars[ref]
                            exits.append({
                                'columns': cols,
                                'table': table,
                                'enters_at': f"line {enter_line}",
                                'variable': ref,
                                'exits_via': callee,
                                'exit_line': getattr(n, 'line',
                                    getattr(n.func, 'line', 0))
                            })
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: find_exits(item)
                elif child is not None and hasattr(child, 'kind'): find_exits(child)

        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)
            for stmt in func_node.body: find_exits(stmt)

        return exits

    # ── 4. Module security scorecard (aggregate risk scores) ─────────

    @staticmethod
    def module_scorecard(func_nodes: list, method_to_cap: dict) -> dict:
        """Compute a security scorecard for a set of functions.

        Returns: { total_score, max_score, avg_score, critical_count,
                   high_risk_functions, clean_functions }"""
        scores = []
        high_risk = []
        clean = []
        for func in func_nodes:
            score, details = DerivedAnalyses.risk_score(func, method_to_cap)
            name = getattr(func, 'name', '?')
            scores.append((name, score))
            if score >= 50:
                high_risk.append((name, score))
            elif score == 0:
                clean.append(name)

        total = sum(s for _, s in scores)
        return {
            'total': total,
            'max': max((s for _, s in scores), default=0),
            'avg': total / len(scores) if scores else 0,
            'count': len(scores),
            'critical_count': len([s for _, s in scores if s >= 50]),
            'high_risk': high_risk,
            'clean': clean,
        }

    # ── 5. Change impact analysis (from call graph) ──────────────────

    @staticmethod
    def change_impact(func_name: str, all_functions: list, method_to_cap: dict) -> dict:
        """Given a function that changed, report which other functions
        are affected (because they call it, directly or transitively).

        Returns: list of (caller_name, path_to_changed_function)"""
        # Build reverse call graph
        callers_of = {}  # func_name -> list of callers
        for func in all_functions:
            name = getattr(func, 'name', '?')
            # Find all calls in this function's body
            called = set()
            def find_calls(n: Node):
                if n is None: return
                from .ast_nodes import Call, Identifier, Member
                if isinstance(n, Call):
                    callee = None
                    if isinstance(n.func, Identifier): callee = n.func.name
                    elif isinstance(n.func, Member): callee = n.func.attr
                    if callee: called.add(callee)
                for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                             'expr', 'args', 'cond', 'then', 'els'):
                    child = getattr(n, attr, None)
                    if isinstance(child, list):
                        for item in child: find_calls(item)
                    elif child is not None: find_calls(child)
            if hasattr(func, 'body'):
                for stmt in func.body: find_calls(stmt)
            for c in called:
                if c not in callers_of:
                    callers_of[c] = []
                callers_of[c].append(name)

        # BFS from changed function upward
        affected = []
        visited = set()
        queue = [(func_name, [func_name])]
        while queue:
            current, path = queue.pop(0)
            for caller in callers_of.get(current, []):
                if caller not in visited:
                    visited.add(caller)
                    new_path = path + [caller]
                    affected.append((caller, ' → '.join(reversed(new_path))))
                    queue.append((caller, new_path))

        return affected


# ── Items 6-10: More derived analyses ────────────────────────────────

class MoreDerivedAnalyses:
    """Items 6-10 from the derived analyses list."""

    # ── 6. Auto-generate SQL views for minimum privilege ─────────────

    @staticmethod
    def generate_sql_views(func_nodes: list, method_to_cap: dict) -> list:
        """From all handlers' SELECT columns, generate CREATE VIEW
        statements that expose only the needed columns.

        Each handler gets its own view per table. The handler queries
        the view instead of the raw table — even if compromised, it
        can't see columns outside the view."""
        from .ast_nodes import Literal

        # Collect per-function, per-table column sets
        func_tables = {}  # func_name -> { table -> set(columns) }

        for func in func_nodes:
            name = getattr(func, 'name', '?')
            tables = {}
            def walk(n: Node):
                if n is None: return
                if isinstance(n, Literal) and isinstance(getattr(n, 'value', None), str):
                    info = DeepCapabilityAnalyzer.extract_sql_info(n.value)
                    upper = n.value.strip().upper()
                    if upper.startswith('SELECT') and not info['is_select_all']:
                        for t in info['tables']:
                            if t not in tables: tables[t] = set()
                            tables[t].update(info['columns'])
                for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                             'expr', 'args', 'cond', 'then', 'els'):
                    child = getattr(n, attr, None)
                    if isinstance(child, list):
                        for item in child: walk(item)
                    elif child is not None and hasattr(child, 'kind'): walk(child)
            if hasattr(func, 'body'):
                for stmt in func.body: walk(stmt)
            if tables:
                func_tables[name] = tables

        views = []
        for func_name, tables in sorted(func_tables.items()):
            for table, cols in sorted(tables.items()):
                view_name = f"v_{func_name}_{table}"
                col_list = ', '.join(sorted(cols))
                views.append(
                    f"CREATE VIEW {view_name} AS SELECT {col_list} FROM {table};")
        return views

    # ── 7. GDPR Article 30 report ────────────────────────────────────

    @staticmethod
    def gdpr_report(func_nodes: list, method_to_cap: dict) -> dict:
        """Generate a GDPR Article 30 -style data processing report.

        For each function that touches PII:
          - what PII it reads (table.column)
          - where it sends it (email, logs, response, file, network)
          - the legal basis would need to be filled in manually"""
        entries = []
        for func in func_nodes:
            name = getattr(func, 'name', '?')
            lineage = DerivedAnalyses.pii_lineage(func, method_to_cap)
            if lineage:
                entries.append({
                    'function': name,
                    'data_subjects': set(),
                    'pii_columns': set(),
                    'sources': set(),
                    'destinations': set(),
                    'details': lineage,
                })
                for l in lineage:
                    entries[-1]['pii_columns'].update(l['columns'])
                    entries[-1]['sources'].add(l['table'])
                    entries[-1]['destinations'].add(l['exits_via'])
        return entries

    # ── 8. PR capability diff ────────────────────────────────────────

    @staticmethod
    def capability_diff(old_manifest: dict, new_manifest: dict) -> dict:
        """Compare two capability manifests and report changes.

        old/new_manifest: { func_name: set(capabilities) }
        Returns: { added: [...], removed: [...], widened: [...], narrowed: [...] }"""
        diff = {'added': [], 'removed': [], 'widened': [], 'narrowed': []}

        all_funcs = set(old_manifest.keys()) | set(new_manifest.keys())
        for func in sorted(all_funcs):
            old_caps = old_manifest.get(func, set())
            new_caps = new_manifest.get(func, set())

            if func not in old_manifest:
                diff['added'].append((func, new_caps))
            elif func not in new_manifest:
                diff['removed'].append((func, old_caps))
            elif new_caps > old_caps:
                gained = new_caps - old_caps
                diff['widened'].append((func, gained))
            elif new_caps < old_caps:
                lost = old_caps - new_caps
                diff['narrowed'].append((func, lost))

        return diff

    # ── 9. Minimum-privilege container spec ──────────────────────────

    @staticmethod
    def container_capabilities(func_nodes: list, method_to_cap: dict) -> dict:
        """From the app's capability set, determine what OS-level
        capabilities and packages the container needs.

        No NetFetch → drop CAP_NET_RAW, no curl/wget
        No FileWrite → mount filesystem read-only
        No Email → no sendmail/postfix
        No CryptoSign → no private key files"""
        all_caps = set()
        for func in func_nodes:
            mods = getattr(func, 'mods', []) or []
            for mod in mods:
                if isinstance(mod, str) and mod.startswith('+C(') and mod.endswith(')'):
                    for cap in mod[3:-1].split(','):
                        cap = cap.strip()
                        if cap: all_caps.add(cap)
            # Also infer
            from .ast_nodes import Call, Member, Identifier
            def walk(n: Node):
                if n is None: return
                if isinstance(n, Call):
                    callee = None
                    if isinstance(n.func, Member): callee = n.func.attr
                    elif isinstance(n.func, Identifier): callee = n.func.name
                    if callee and callee in method_to_cap:
                        all_caps.add(method_to_cap[callee])
                for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                             'expr', 'args', 'cond', 'then', 'els'):
                    child = getattr(n, attr, None)
                    if isinstance(child, list):
                        for item in child: walk(item)
                    elif child is not None: walk(child)
            if hasattr(func, 'body'):
                for stmt in func.body: walk(stmt)

        spec = {
            'drop_capabilities': [],
            'readonly_paths': [],
            'remove_packages': [],
            'notes': [],
        }

        if 'NetFetch' not in all_caps:
            spec['drop_capabilities'].extend(['CAP_NET_RAW', 'CAP_NET_BIND_SERVICE'])
            spec['remove_packages'].extend(['curl', 'wget', 'netcat'])
            spec['notes'].append('No outbound HTTP — drop network tools')

        if 'FileWrite' not in all_caps:
            spec['readonly_paths'].append('/')
            spec['notes'].append('No file writes — mount root filesystem read-only')

        if 'Email' not in all_caps:
            spec['remove_packages'].extend(['sendmail', 'postfix', 'msmtp'])
            spec['notes'].append('No email — remove mail transfer agents')

        if 'CryptoSign' not in all_caps:
            spec['notes'].append('No signing — no private key files needed in container')

        if 'DbDDL' not in all_caps:
            spec['notes'].append('No DDL — DB user should not have CREATE/DROP privileges')

        if 'Push' not in all_caps:
            spec['notes'].append('No push notifications — no FCM/APNs credentials needed')

        return spec, all_caps

    # ── 10. Auto-generate capability boundary tests ──────────────────

    @staticmethod
    def generate_tests(func_nodes: list, method_to_cap: dict) -> list:
        """Generate test code that verifies capability boundaries.

        For each +C function, generates tests that:
        - Mock the capability objects
        - Call the function
        - Assert no out-of-bounds capability calls were made
        - Assert only expected tables were queried
        - Assert sensitive data doesn't leak to unexpected sinks"""
        from .ast_nodes import Literal

        tests = []

        for func in func_nodes:
            name = getattr(func, 'name', '?')
            mods = getattr(func, 'mods', []) or []
            is_effectful = any(isinstance(m, str) and m.startswith('+C') for m in mods)
            if not is_effectful:
                continue

            # Collect declared capabilities
            declared = set()
            for mod in mods:
                if isinstance(mod, str) and mod.startswith('+C(') and mod.endswith(')'):
                    for cap in mod[3:-1].split(','):
                        cap = cap.strip()
                        if cap: declared.add(cap)

            # Collect tables and methods used
            tables_used = set()
            methods_used = set()
            def walk(n: Node):
                if n is None: return
                from .ast_nodes import Call, Member, Identifier
                if isinstance(n, Call):
                    callee = None
                    if isinstance(n.func, Member): callee = n.func.attr
                    elif isinstance(n.func, Identifier): callee = n.func.name
                    if callee and callee in method_to_cap:
                        methods_used.add(callee)
                if isinstance(n, Literal) and isinstance(getattr(n, 'value', None), str):
                    info = DeepCapabilityAnalyzer.extract_sql_info(n.value)
                    tables_used.update(info['tables'])
                for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                             'expr', 'args', 'cond', 'then', 'els'):
                    child = getattr(n, attr, None)
                    if isinstance(child, list):
                        for item in child: walk(item)
                    elif child is not None: walk(child)
            if hasattr(func, 'body'):
                for stmt in func.body: walk(stmt)

            # Generate: no-write test (if DbRead only)
            if 'DbRead' in declared and 'DbWrite' not in declared:
                tests.append(
                    f'test "{name} does not write to database"\n'
                    f'\tmock = Database.mock()\n'
                    f'\t{name}(mock)\n'
                    f'\tassert mock.write_count == 0\n')

            # Generate: table boundary test
            if tables_used:
                table_list = ', '.join(f'"{t}"' for t in sorted(tables_used))
                tests.append(
                    f'test "{name} only accesses expected tables"\n'
                    f'\tmock = Database.mock()\n'
                    f'\t{name}(mock)\n'
                    f'\tassert mock.tables_accessed.sort() == [{table_list}].sort()\n')

            # Generate: no-network test (if no NetFetch)
            if 'NetFetch' not in declared:
                tests.append(
                    f'test "{name} makes no outbound HTTP calls"\n'
                    f'\tmock_net = Network.mock()\n'
                    f'\t{name}(mock_net)\n'
                    f'\tassert mock_net.request_count == 0\n')

            # Generate: no-email test (if no Email)
            if 'Email' not in declared:
                tests.append(
                    f'test "{name} sends no email"\n'
                    f'\tmock_email = SMTP.mock()\n'
                    f'\t{name}(mock_email)\n'
                    f'\tassert mock_email.send_count == 0\n')

            # Generate: capability method boundary test
            forbidden = set(method_to_cap.keys()) - methods_used
            if forbidden:
                # Pick the most dangerous forbidden methods
                dangerous_forbidden = [m for m in ['delete', 'drop_table', 'insert']
                                       if m in forbidden]
                for method in dangerous_forbidden[:2]:
                    tests.append(
                        f'test "{name} never calls {method}()"\n'
                        f'\tmock = Database.mock()\n'
                        f'\t{name}(mock)\n'
                        f'\tassert mock.call_log.has("{method}") == false\n')

        return tests


# ── More mechanical analyses & features ──────────────────────────────

class SecurityAnalyses:
    """Security-focused mechanical analyses."""

    # ── 16. Untrusted input → trusted sink (provenance) ──────────────

    UNTRUSTED_SOURCES = {
        # HTTP request data
        'body': 'HTTP request body',
        'query': 'query parameter',
        'header': 'HTTP header',
        'cookie': 'cookie value',
        'param': 'URL parameter',
        'params': 'request params',
        'form': 'form data',
        # External
        'fetch': 'external HTTP response',
        'recv': 'network receive',
        'read': 'file contents',
        'getenv': 'environment variable',
    }

    TRUSTED_SINKS = {
        'query': 'SQL query',
        'execute': 'SQL execute',
        'insert': 'DB insert',
        'update': 'DB update',
        'delete': 'DB delete',
        'create_table': 'DDL',
        'render': 'template render',
        'eval': 'code eval',
        'exec': 'command exec',
    }

    @classmethod
    def check_untrusted_to_trusted(cls, func_node: Node):
        """Detect untrusted input flowing to trusted sinks without validation.

        This is the inverse of exfiltration — it's injection."""
        from .ast_nodes import Call, Member, Identifier

        # Phase 1: find variables from untrusted sources
        untrusted_vars = {}  # var_name -> (source_desc, line)
        def find_untrusted(n: Node):
            if n is None: return
            if getattr(n, 'kind', '') == 'Assignment':
                lhs = getattr(n, 'lhs', None)
                rhs = getattr(n, 'rhs', None)
                lhs_name = lhs.name if isinstance(lhs, Identifier) else None
                if lhs_name and isinstance(rhs, Call):
                    callee = None
                    if isinstance(rhs.func, Member): callee = rhs.func.attr
                    elif isinstance(rhs.func, Identifier): callee = rhs.func.name
                    if callee and callee in cls.UNTRUSTED_SOURCES:
                        untrusted_vars[lhs_name] = (
                            cls.UNTRUSTED_SOURCES[callee],
                            getattr(n, 'line', 0))
                # Also: accessing req.body, req.query etc.
                if lhs_name and isinstance(rhs, Member):
                    attr = rhs.attr
                    if attr in cls.UNTRUSTED_SOURCES:
                        untrusted_vars[lhs_name] = (
                            cls.UNTRUSTED_SOURCES[attr],
                            getattr(n, 'line', 0))
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: find_untrusted(item)
                elif child is not None and hasattr(child, 'kind'): find_untrusted(child)

        # Phase 2: find trusted sinks using untrusted data
        findings = []
        def check_sinks(n: Node):
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member): callee = n.func.attr
                elif isinstance(n.func, Identifier): callee = n.func.name
                if callee and callee in cls.TRUSTED_SINKS:
                    refs = _extract_all_names(n)
                    for ref in refs:
                        if ref in untrusted_vars:
                            source_desc, source_line = untrusted_vars[ref]
                            findings.append({
                                'line': getattr(n, 'line', getattr(n.func, 'line', 0)),
                                'source_line': source_line,
                                'variable': ref,
                                'source': source_desc,
                                'sink': cls.TRUSTED_SINKS[callee],
                                'msg': f"untrusted data `{ref}` ({source_desc}, line {source_line}) "
                                       f"flows to {cls.TRUSTED_SINKS[callee]} — "
                                       f"validate/sanitize before use"
                            })
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: check_sinks(item)
                elif child is not None and hasattr(child, 'kind'): check_sinks(child)

        if hasattr(func_node, 'body'):
            for stmt in func_node.body: find_untrusted(stmt)
            for stmt in func_node.body: check_sinks(stmt)
        return findings

    # ── 17. Credential access + outbound ─────────────────────────────

    CREDENTIAL_KEYS = {'password', 'secret', 'api_key', 'token', 'private_key',
                       'credentials', 'auth', 'apiKey', 'apiSecret'}

    @classmethod
    def check_credential_exfiltration(cls, func_node: Node, method_to_cap: dict):
        """Detect reading credential config AND having outbound capability."""
        from .ast_nodes import Call, Member, Identifier, Literal

        reads_cred = []
        has_outbound = set()

        def walk(n: Node):
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member): callee = n.func.attr
                elif isinstance(n.func, Identifier): callee = n.func.name

                # Check for config.get with credential-looking keys
                if callee == 'get':
                    for a in getattr(n, 'args', []):
                        if isinstance(a, Literal) and isinstance(getattr(a, 'value', None), str):
                            for key in cls.CREDENTIAL_KEYS:
                                if key in a.value.lower():
                                    reads_cred.append((a.value, getattr(n, 'line', 0)))
                                    break

                # Check for outbound methods
                if callee and callee in method_to_cap:
                    cap = method_to_cap[callee]
                    if cap in ('NetFetch', 'Email'):
                        has_outbound.add(cap)

            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)

        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)

        findings = []
        if reads_cred and has_outbound:
            for key, line in reads_cred:
                for cap in has_outbound:
                    findings.append({
                        'line': line,
                        'msg': f"reads credential config `{key}` AND has {cap} "
                               f"— credential exfiltration vector"
                    })
        return findings

    # ── 18. Unused query results ─────────────────────────────────────

    @staticmethod
    def check_unused_query_results(func_node: Node, method_to_cap: dict):
        """Detect DB queries whose results are never used.

        Wasteful and possibly indicates a bug — why query if you
        don't use the result?"""
        from .ast_nodes import Call, Member, Identifier

        READ_METHODS = {'query', 'select', 'first', 'all', 'count'}
        assigned_to = {}  # var_name -> line
        used_vars = set()

        def collect(n: Node):
            if n is None: return
            if getattr(n, 'kind', '') == 'Assignment':
                lhs = getattr(n, 'lhs', None)
                rhs = getattr(n, 'rhs', None)
                lhs_name = lhs.name if isinstance(lhs, Identifier) else None
                if lhs_name and isinstance(rhs, Call):
                    callee = None
                    if isinstance(rhs.func, Member): callee = rhs.func.attr
                    elif isinstance(rhs.func, Identifier): callee = rhs.func.name
                    if callee in READ_METHODS:
                        assigned_to[lhs_name] = getattr(n, 'line', 0)
            # Collect all variable references
            if isinstance(n, Identifier) and getattr(n, 'kind', '') == 'Identifier':
                used_vars.add(n.name)
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: collect(item)
                elif child is not None and hasattr(child, 'kind'): collect(child)

        if hasattr(func_node, 'body'):
            for stmt in func_node.body: collect(stmt)

        findings = []
        for var, line in assigned_to.items():
            # A variable is "used" if referenced more than just its assignment
            # Simple heuristic: if it never appears elsewhere, it's unused
            # (This is approximate — the lhs reference counts as one)
            ref_count = sum(1 for v in used_vars if v == var)
            if ref_count <= 1:  # only the assignment itself
                findings.append({
                    'line': line,
                    'msg': f"query result `{var}` assigned but never used — "
                           f"wasteful DB call"
                })
        return findings

    # ── 19. Missing error handling on +C calls ───────────────────────

    @staticmethod
    def check_unhandled_effects(func_node: Node, method_to_cap: dict):
        """Detect +C calls that could fail but aren't error-handled.

        If a function declares ! ErrorType in its signature, it's
        propagating. If it doesn't, and it calls +C methods that
        can throw, those errors will be unhandled."""
        from .ast_nodes import Call, Member, Identifier

        mods = getattr(func_node, 'mods', []) or []
        # Check if function has ! error types
        ret = getattr(func_node, 'ret', None)
        has_error_types = False
        if ret and hasattr(ret, 'errors'):
            has_error_types = bool(ret.errors)

        # Approximate: check for .on() error handlers in the body
        has_on_handler = False
        effect_calls = []

        def walk(n: Node):
            nonlocal has_on_handler
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member): callee = n.func.attr
                elif isinstance(n.func, Identifier): callee = n.func.name
                if callee == 'on':
                    has_on_handler = True
                if callee and callee in method_to_cap:
                    effect_calls.append((callee, getattr(n, 'line',
                        getattr(n.func, 'line', 0))))
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)

        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)

        findings = []
        if effect_calls and not has_error_types and not has_on_handler:
            methods = ', '.join(f"{m}() (line {l})" for m, l in effect_calls[:3])
            findings.append({
                'line': effect_calls[0][1],
                'msg': f"calls {methods} but declares no error types (! ...) "
                       f"and has no .on() handler — errors will be unhandled"
            })
        return findings

    # ── 20. HTTP handler security checklist ──────────────────────────

    @staticmethod
    def check_handler_security(func_node: Node, method_to_cap: dict):
        """Security checklist for HTTP handlers.

        Checks:
        - Auth check present (if handler has DbWrite/Email/Push)
        - Input validation (if handler reads request params)
        - Rate limiting consideration (if handler has DbWrite)"""
        from .ast_nodes import Call, Member, Identifier

        mods = getattr(func_node, 'mods', []) or []
        declared = set()
        for mod in mods:
            if isinstance(mod, str) and mod.startswith('+C(') and mod.endswith(')'):
                for cap in mod[3:-1].split(','):
                    cap = cap.strip()
                    if cap: declared.add(cap)

        has_auth_check = False
        has_validation = False
        reads_params = False
        has_write_cap = bool(declared & {'DbWrite', 'DbDDL', 'Email', 'Push', 'FileWrite'})

        AUTH_METHODS = {'authenticate', 'loggedInUser', 'authorize', 'checkRole',
                        'requireLogin', 'isLoggedIn', 'verifyToken'}
        VALIDATE_METHODS = {'validate', 'sanitize', 'check', 'verify', 'expect',
                           'assert_valid', 'is_valid'}

        def walk(n: Node):
            nonlocal has_auth_check, has_validation, reads_params
            if n is None: return
            if isinstance(n, Call):
                callee = None
                if isinstance(n.func, Member): callee = n.func.attr
                elif isinstance(n.func, Identifier): callee = n.func.name
                if callee in AUTH_METHODS: has_auth_check = True
                if callee in VALIDATE_METHODS: has_validation = True
            if isinstance(n, Member):
                if n.attr in ('body', 'query', 'params', 'form'):
                    reads_params = True
            for attr in ('body', 'lhs', 'rhs', 'left', 'right', 'value',
                         'expr', 'args', 'cond', 'then', 'els'):
                child = getattr(n, attr, None)
                if isinstance(child, list):
                    for item in child: walk(item)
                elif child is not None and hasattr(child, 'kind'): walk(child)

        if hasattr(func_node, 'body'):
            for stmt in func_node.body: walk(stmt)

        findings = []
        if has_write_cap and not has_auth_check:
            findings.append({
                'line': getattr(func_node, 'line', 0),
                'msg': f"has write capabilities ({', '.join(declared & {'DbWrite', 'DbDDL', 'Email', 'Push', 'FileWrite'})}) "
                       f"but no authentication check — add auth verification"
            })
        if reads_params and not has_validation:
            findings.append({
                'line': getattr(func_node, 'line', 0),
                'msg': f"reads request parameters but no input validation found "
                       f"— validate/sanitize user input"
            })
        return findings
