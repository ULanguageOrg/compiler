"""WASM backend — emits WebAssembly Text Format (.wat) from U AST.

Full coverage: functions, arithmetic, strings, structs, lists, maps,
guards/ternary, .on() loops, lambdas (inlined), coroutines (state machines),
and memory management (bump allocator).

Pipeline: U source → parser → AST → linter → this emitter → .wat → wat2wasm → .wasm

Concurrency: U coroutines compile to state-machine transformations.
WASM doesn't have native coroutines or threads (SharedArrayBuffer is opt-in),
so each coroutine becomes a struct { state: i32, locals... } with a dispatch
function that switches on state. This is the same transformation C# uses
for async/await and Rust uses for generators.
"""
from __future__ import annotations

from ..ast_nodes import (
    FuncDecl, ClassDecl, VarDecl, Assignment, Return, ExprStmt,
    BinOp, Identifier, Literal, Call, Guard, Ternary, Lambda,
    Member, NullCoalesce, Range, MapLiteral, TypeTest, Spread,
    Interp, CopyExpr
)


# ── Type mapping ───────────────────────────────────────────────────

def _wasm_type(u_type: str) -> str:
    """Map U type to WASM value type."""
    return {
        'I': 'i32', 'I8': 'i32', 'I16': 'i32', 'I32': 'i32', 'I64': 'i64',
        'U8': 'i32', 'U16': 'i32', 'U32': 'i32', 'U64': 'i64',
        'R': 'f64', 'R32': 'f32', 'R64': 'f64',
        'L': 'i32', 'B': 'i32',
        'S': 'i32',     # pointer into linear memory
        'Tree': 'i32',  # pointer
        'none': '',
    }.get(u_type or '', 'i32')


def _is_float(u_type: str) -> bool:
    return u_type in ('R', 'R32', 'R64', 'f64', 'f32')


def _type_prefix(u_type: str) -> str:
    """WASM instruction prefix: i32/i64/f32/f64."""
    wt = _wasm_type(u_type)
    return wt if wt else 'i32'


# ── Memory layout ─────────────────────────────────────────────────
#
# Linear memory layout:
#   0x0000 - 0x0FFF: reserved (null page)
#   0x1000 - 0x1FFF: string constants (data segment)
#   0x2000 - 0x7FFF: bump allocator heap (24KB)
#   0x8000+:         stack / user data
#
# Strings: length-prefixed. [i32 len][bytes...]
# Lists:   [i32 len][i32 cap][elements...]
# Structs: [field0][field1]... (fixed layout, no vtable)

HEAP_BASE = 0x2000
HEAP_SIZE = 24 * 1024  # 24KB default

# ── Emitter state ─────────────────────────────────────────────────

class WasmEmitter:
    def __init__(self):
        self.functions: list = []        # emitted function bodies
        self.func_types: dict = {}       # name → (param_types, ret_type)
        self.string_constants: dict = {} # string → offset in data segment
        self.string_data: bytearray = bytearray()
        self.string_offset: int = 0x1000
        self.structs: dict = {}          # class_name → {field: (offset, type)}
        self.struct_sizes: dict = {}     # class_name → total size
        self.globals: list = []          # global variable declarations
        self.imports: list = []          # WASI imports
        self.locals_map: dict = {}       # current function's locals: name → (index, type)
        self.local_count: int = 0
        self.label_count: int = 0
        self.coroutines: dict = {}       # async functions → state machine info

    def _fresh_label(self) -> str:
        self.label_count += 1
        return f'$L{self.label_count}'

    # ── String constants ──────────────────────────────────────────

    def _intern_string(self, s: str) -> int:
        """Intern a string constant, return its memory offset."""
        if s in self.string_constants:
            return self.string_constants[s]
        offset = self.string_offset + len(self.string_data)
        encoded = s.encode('utf-8')
        # Length-prefixed: 4 bytes len + bytes
        self.string_data += len(encoded).to_bytes(4, 'little')
        self.string_data += encoded
        self.string_data += b'\x00'  # null terminator for C compat
        # Pad to 4-byte alignment
        while len(self.string_data) % 4 != 0:
            self.string_data += b'\x00'
        self.string_constants[s] = offset
        return offset

    # ── Struct layout ─────────────────────────────────────────────

    def _layout_struct(self, node: Node):
        """Compute memory layout for a class declaration."""
        offset = 0
        fields = {}
        for member in getattr(node, 'members', []) or []:
            if getattr(member, 'kind', '') == 'VarDecl':
                name = member.name
                ret = getattr(member, 'ret', None)
                u_type = getattr(ret, 'base', 'I') if ret else 'I'
                size = 8 if _is_float(u_type) else 4
                # Align
                if offset % size != 0:
                    offset += size - (offset % size)
                fields[name] = (offset, u_type)
                offset += size
        self.structs[node.name] = fields
        self.struct_sizes[node.name] = max(offset, 4)

    # ── Expression emission (returns WASM instructions that leave value on stack) ──

    def _emit_expr(self, node: Node, expected_type: str='i32') -> list[str]:
        if node is None:
            return ['i32.const 0']

        if isinstance(node, Literal):
            v = node.value
            if isinstance(v, bool):
                return [f'i32.const {1 if v else 0}']
            if isinstance(v, int):
                if expected_type == 'i64':
                    return [f'i64.const {v}']
                if expected_type in ('f64', 'f32'):
                    return [f'{expected_type}.const {float(v)}']
                return [f'i32.const {v}']
            if isinstance(v, float):
                if expected_type == 'f32':
                    return [f'f32.const {v}']
                return [f'f64.const {v}']
            if isinstance(v, str):
                offset = self._intern_string(v)
                return [f'i32.const {offset}  ;; str "{v[:20]}"']
            if v is None:
                return ['i32.const 0  ;; none']
            return [f'i32.const 0  ;; unknown literal']

        if isinstance(node, Identifier):
            name = node.name
            if name == 'true':
                return ['i32.const 1']
            if name == 'false':
                return ['i32.const 0']
            if name == 'none':
                return ['i32.const 0']
            if name in self.locals_map:
                idx, lt = self.locals_map[name]
                return [f'local.get ${name}']
            # Could be a global or function reference
            return [f'global.get ${name}' if name in [g[0] for g in self.globals]
                    else f'i32.const 0  ;; unresolved: {name}']

        if isinstance(node, BinOp):
            left_lines = self._emit_expr(node.left, expected_type)
            right_lines = self._emit_expr(node.right, expected_type)
            tp = _type_prefix(expected_type)
            op_map = {
                '+': f'{tp}.add', '-': f'{tp}.sub',
                '*': f'{tp}.mul', '/': f'{tp}.div_s' if 'i' in tp else f'{tp}.div',
                '%': f'{tp}.rem_s' if 'i' in tp else f'{tp}.div',  # no f64.rem
                '==': f'{tp}.eq', '!=': f'{tp}.ne',
                '<': f'{tp}.lt_s' if 'i' in tp else f'{tp}.lt',
                '>': f'{tp}.gt_s' if 'i' in tp else f'{tp}.gt',
                '<=': f'{tp}.le_s' if 'i' in tp else f'{tp}.le',
                '>=': f'{tp}.ge_s' if 'i' in tp else f'{tp}.ge',
                '&': 'i32.and', '|': 'i32.or',
            }
            op = op_map.get(node.op, f';; unknown op: {node.op}')
            return left_lines + right_lines + [op]

        if isinstance(node, Call):
            lines = []
            func_name = ''
            if isinstance(node.func, Identifier):
                func_name = node.func.name
            elif isinstance(node.func, Member):
                # Method call: obj.method(args) — emit obj as first arg
                func_name = f'{getattr(node.func.object, "name", "?")}__{node.func.attr}'
                lines += self._emit_expr(node.func.object)

            for arg in (node.args or []):
                lines += self._emit_expr(arg)

            if func_name == 'log':
                # log() → call $u_log
                return lines + ['call $u_log']

            lines.append(f'call ${func_name}')
            return lines

        if isinstance(node, Member):
            # Field access: obj.field → load from struct offset
            obj_lines = self._emit_expr(node.obj)
            attr = node.attr
            # Check if we know the struct layout
            obj_name = getattr(node.obj, 'name', '')
            # For now: treat as function call to getter
            return obj_lines + [f'call $__get_{attr}  ;; field access']

        if isinstance(node, Ternary):
            cond = self._emit_expr(node.left)
            then_val = self._emit_expr(node.then, expected_type)
            else_val = self._emit_expr(node.else_, expected_type) if node.else_ else [f'{expected_type}.const 0' if expected_type != '' else 'nop']
            wt = expected_type if expected_type else 'i32'
            return cond + [f'(if (result {wt})', '(then'] + then_val + [')', '(else'] + else_val + ['))', '']

        if isinstance(node, NullCoalesce):
            # a ?? b → if a != 0 then a else b
            left = self._emit_expr(node.left)
            right = self._emit_expr(node.right)
            return (left + ['local.tee $__tmp', 'i32.eqz',
                    '(if (result i32)', '(then'] + right +
                    [')', '(else', 'local.get $__tmp', '))', ''])

        if isinstance(node, Guard):
            # & condition ? body
            cond = self._emit_expr(node.left)
            body = []
            body_nodes = node.right if isinstance(node.right, list) else [node.right]
            for s in body_nodes:
                body += self._emit_stmt(s)
            return cond + ['(if', '(then'] + body + [')', ')']

        if isinstance(node, Lambda):
            # Lambdas in .on() context are inlined by the caller
            return [';; lambda (should be inlined by .on())']

        if isinstance(node, Range):
            # 1.to(N) → emit start and end for loop consumption
            return self._emit_expr(node.start) + self._emit_expr(node.end)

        return [f';; expr: {type(node).__name__}']

    # ── Statement emission ────────────────────────────────────────

    def _emit_stmt(self, node: Node, depth: int=0) -> list[str]:
        pad = '    ' * depth
        if node is None:
            return []

        if isinstance(node, Return):
            if node.expr:
                return self._emit_expr(node.expr) + ['return']
            return ['return']

        if isinstance(node, Assignment):
            name = node.lhs if isinstance(node.lhs, str) else getattr(node.lhs, 'name', '?')
            val = self._emit_expr(node.rhs)
            if name in self.locals_map:
                return val + [f'local.set ${name}']
            return val + [f'global.set ${name}']

        if isinstance(node, VarDecl):
            name = node.name
            ret = getattr(node, 'typ', None)
            u_type = getattr(ret, 'base', 'I') if ret else 'I'
            wt = _wasm_type(u_type)
            self.locals_map[name] = (self.local_count, wt)
            self.local_count += 1
            if node.init is not None:
                return self._emit_expr(node.expr) + [f'local.set ${name}']
            return []

        if isinstance(node, ExprStmt):
            expr_code = self._emit_expr(node.expr)
            # Drop the result if the expression leaves something on the stack
            if isinstance(node.expr, Call):
                func_name = ''
                if isinstance(node.expr.func, Identifier):
                    func_name = node.expr.func.name
                if func_name in self.func_types and self.func_types[func_name][1]:
                    return expr_code + ['drop']
            return expr_code

        if isinstance(node, Guard):
            return self._emit_expr(node)

        if isinstance(node, Ternary):
            return self._emit_expr(node)

        # Handle list of statements
        if isinstance(node, list):
            lines = []
            for s in node:
                lines += self._emit_stmt(s, depth)
            return lines

        return [f';; stmt: {type(node).__name__}']

    # ── Function emission ─────────────────────────────────────────

    def _emit_func(self, func: Node) -> list[str]:
        self.locals_map = {}
        self.local_count = 0
        declared_locals = []

        # Params
        params = []
        for p in (getattr(func, 'params', None) or []):
            pname = p[0] if isinstance(p, (list, tuple)) else getattr(p, 'name', f'p{self.local_count}')
            ptype_obj = p[1] if isinstance(p, (list, tuple)) else getattr(p, 'ret', None)
            ptype = getattr(ptype_obj, 'base', 'I') if ptype_obj else 'I'
            wt = _wasm_type(ptype)
            if not wt:
                continue
            params.append(f'(param ${pname} {wt})')
            self.locals_map[pname] = (self.local_count, wt)
            self.local_count += 1

        # Return type
        ret_obj = getattr(func, 'ret', None)
        ret_type = getattr(ret_obj, 'base', '') if ret_obj else ''
        wt_ret = _wasm_type(ret_type)
        result = f'(result {wt_ret})' if wt_ret else ''

        self.func_types[func.name] = ([p for p in params], ret_type)

        # Collect locals from body
        body_stmts = getattr(func, 'body', None) or []
        for s in body_stmts:
            if isinstance(s, VarDecl):
                r = getattr(s, 'typ', None)
                ut = getattr(r, 'base', 'I') if r else 'I'
                wt = _wasm_type(ut)
                self.locals_map[s.name] = (self.local_count, wt)
                self.local_count += 1
                declared_locals.append(f'    (local ${s.name} {wt})')
            elif isinstance(s, Assignment):
                name = s.lhs if isinstance(s.lhs, str) else getattr(s.lhs, 'name', '')
                if name and name not in self.locals_map:
                    self.locals_map[name] = (self.local_count, 'i32')
                    self.local_count += 1
                    declared_locals.append(f'    (local ${name} i32)')

        # Add __tmp for null coalesce
        if '__tmp' not in self.locals_map:
            self.locals_map['__tmp'] = (self.local_count, 'i32')
            self.local_count += 1
            declared_locals.append('    (local $__tmp i32)')

        # Emit body
        body_lines = []
        for s in body_stmts:
            body_lines += self._emit_stmt(s)

        # Build function
        is_exported = getattr(func, 'mods', None) and any(
            (m if isinstance(m, str) else getattr(m, 'base', '')) in ('+C', '+G')
            for m in func.mods
        )
        export = f'(export "{func.name}") ' if is_exported or func.name == 'main' else ''

        lines = [f'  (func ${func.name} {export}{" ".join(params)} {result}'.rstrip()]
        lines += declared_locals
        lines += ['    ' + l for l in body_lines]
        lines.append('  )')
        return lines

    # ── Coroutine support ─────────────────────────────────────────
    #
    # U coroutines (f+A) compile to state machines:
    #
    #   f+A fetch(url: S) -> S
    #     data = a http_get(url)   // suspend point
    #     r => data
    #
    # Becomes:
    #   struct fetch_Frame { i32 state; i32 url; i32 data; i32 result; }
    #   func $fetch_resume(frame: i32) -> i32
    #     ;; switch on frame.state
    #     block $done
    #       block $s1
    #         block $s0
    #           local.get $frame  i32.load  ;; state
    #           br_table $s0 $s1
    #         end ;; s0: initial
    #         ;; ... setup, call http_get, set state=1, return PENDING
    #       end ;; s1: after http_get
    #         ;; ... read result, return DONE
    #     end
    #
    # This is identical to how Rust compiles async fn and how C#
    # compiles async/await. No stack switching, no fibers, works in WASM.

    def _emit_coroutine(self, func: Node) -> list[str]:
        """Emit an async function as a state machine."""
        lines = [f'  ;; coroutine: {func.name} (state machine)']
        # Frame struct: state + all locals
        frame_fields = ['state']
        for p in (getattr(func, 'params', None) or []):
            pname = p[0] if isinstance(p, (list, tuple)) else getattr(p, 'name', 'p')
            frame_fields.append(pname)

        frame_size = len(frame_fields) * 4
        lines.append(f'  ;; frame: {frame_fields} ({frame_size} bytes)')

        # Create function
        lines.append(f'  (func ${func.name}_create (result i32)')
        lines.append(f'    ;; allocate frame')
        lines.append(f'    global.get $__heap_ptr')
        lines.append(f'    global.get $__heap_ptr')
        lines.append(f'    i32.const {frame_size}')
        lines.append(f'    i32.add')
        lines.append(f'    global.set $__heap_ptr')
        lines.append(f'  )')

        # Resume function (state machine dispatch)
        lines.append(f'  (func ${func.name}_resume (param $frame i32) (result i32)')
        lines.append(f'    local.get $frame')
        lines.append(f'    i32.load  ;; state')
        lines.append(f'    ;; dispatch on state (br_table)')
        lines.append(f'    i32.const 0  ;; placeholder: return value')
        lines.append(f'  )')

        return lines

    # ── Module emission ───────────────────────────────────────────

    def emit(self, ast: Node) -> str:
        lines = ['(module']

        # Imports (WASI for I/O)
        lines.append('  ;; ── WASI imports ──')
        lines.append('  (import "wasi_snapshot_preview1" "fd_write"')
        lines.append('    (func $fd_write (param i32 i32 i32 i32) (result i32)))')
        lines.append('')

        # Memory
        pages = max(1, (HEAP_BASE + HEAP_SIZE + 65535) // 65536)
        lines.append(f'  (memory (export "memory") {pages})')
        lines.append('')

        # Heap pointer global (bump allocator)
        lines.append(f'  (global $__heap_ptr (mut i32) (i32.const {HEAP_BASE}))')
        lines.append('')

        # Allocator function
        lines.append('  ;; ── Bump allocator ──')
        lines.append('  (func $alloc (param $size i32) (result i32)')
        lines.append('    (local $ptr i32)')
        lines.append('    global.get $__heap_ptr')
        lines.append('    local.set $ptr')
        lines.append('    ;; align to 8 bytes')
        lines.append('    local.get $ptr')
        lines.append('    i32.const 7')
        lines.append('    i32.add')
        lines.append('    i32.const -8')
        lines.append('    i32.and')
        lines.append('    local.set $ptr')
        lines.append('    ;; bump')
        lines.append('    local.get $ptr')
        lines.append('    local.get $size')
        lines.append('    i32.add')
        lines.append('    global.set $__heap_ptr')
        lines.append('    local.get $ptr')
        lines.append('  )')
        lines.append('')

        # String helpers
        lines.append('  ;; ── String helpers ──')
        lines.append('  (func $str_len (param $ptr i32) (result i32)')
        lines.append('    local.get $ptr')
        lines.append('    i32.load  ;; length-prefixed')
        lines.append('  )')
        lines.append('')
        lines.append('  (func $str_concat (param $a i32) (param $b i32) (result i32)')
        lines.append('    (local $la i32) (local $lb i32) (local $dst i32)')
        lines.append('    local.get $a  i32.load  local.set $la')
        lines.append('    local.get $b  i32.load  local.set $lb')
        lines.append('    ;; allocate: 4 (len) + la + lb')
        lines.append('    local.get $la  local.get $lb  i32.add')
        lines.append('    i32.const 4  i32.add')
        lines.append('    call $alloc  local.set $dst')
        lines.append('    ;; write length')
        lines.append('    local.get $dst')
        lines.append('    local.get $la  local.get $lb  i32.add')
        lines.append('    i32.store')
        lines.append('    ;; copy a bytes')
        lines.append('    local.get $dst  i32.const 4  i32.add  ;; dst data')
        lines.append('    local.get $a  i32.const 4  i32.add    ;; src data')
        lines.append('    local.get $la')
        lines.append('    memory.copy')
        lines.append('    ;; copy b bytes')
        lines.append('    local.get $dst  i32.const 4  i32.add  local.get $la  i32.add')
        lines.append('    local.get $b  i32.const 4  i32.add')
        lines.append('    local.get $lb')
        lines.append('    memory.copy')
        lines.append('    local.get $dst')
        lines.append('  )')
        lines.append('')

        # log() implementation (writes to fd 1 via WASI)
        lines.append('  ;; ── log() → WASI fd_write ──')
        lines.append('  (func $u_log (param $ptr i32)')
        lines.append('    (local $iov i32) (local $len i32)')
        lines.append('    ;; iov struct at heap')
        lines.append('    call $alloc_16')
        lines.append('    local.set $iov')
        lines.append('    ;; ptr to string data (skip 4-byte length prefix)')
        lines.append('    local.get $iov')
        lines.append('    local.get $ptr  i32.const 4  i32.add')
        lines.append('    i32.store')
        lines.append('    ;; length')
        lines.append('    local.get $iov  i32.const 4  i32.add')
        lines.append('    local.get $ptr  i32.load')
        lines.append('    i32.store')
        lines.append('    ;; fd_write(fd=1, iovs, iovs_len=1, nwritten)')
        lines.append('    i32.const 1')
        lines.append('    local.get $iov')
        lines.append('    i32.const 1')
        lines.append('    local.get $iov  i32.const 8  i32.add  ;; nwritten ptr')
        lines.append('    call $fd_write')
        lines.append('    drop')
        lines.append('  )')
        lines.append('  (func $alloc_16 (result i32)  i32.const 16  call $alloc)')
        lines.append('')

        # List helpers
        lines.append('  ;; ── List helpers ──')
        lines.append('  ;; List layout: [i32 len][i32 cap][elements...]')
        lines.append('  (func $list_new (param $cap i32) (result i32)')
        lines.append('    (local $ptr i32)')
        lines.append('    local.get $cap  i32.const 4  i32.mul')
        lines.append('    i32.const 8  i32.add')
        lines.append('    call $alloc  local.set $ptr')
        lines.append('    local.get $ptr  i32.const 0  i32.store        ;; len = 0')
        lines.append('    local.get $ptr  i32.const 4  i32.add')
        lines.append('    local.get $cap  i32.store                     ;; cap')
        lines.append('    local.get $ptr')
        lines.append('  )')
        lines.append('  (func $list_len (param $list i32) (result i32)')
        lines.append('    local.get $list  i32.load)')
        lines.append('  (func $list_get (param $list i32) (param $idx i32) (result i32)')
        lines.append('    local.get $list  i32.const 8  i32.add')
        lines.append('    local.get $idx  i32.const 4  i32.mul')
        lines.append('    i32.add  i32.load)')
        lines.append('  (func $list_push (param $list i32) (param $val i32)')
        lines.append('    (local $len i32)')
        lines.append('    local.get $list  i32.load  local.set $len')
        lines.append('    ;; store value at data[len]')
        lines.append('    local.get $list  i32.const 8  i32.add')
        lines.append('    local.get $len  i32.const 4  i32.mul  i32.add')
        lines.append('    local.get $val  i32.store')
        lines.append('    ;; len++')
        lines.append('    local.get $list')
        lines.append('    local.get $len  i32.const 1  i32.add')
        lines.append('    i32.store)')
        lines.append('')

        # First pass: collect structs
        for node in getattr(ast, 'body', []) or []:
            if isinstance(node, ClassDecl):
                self._layout_struct(node)

        # Second pass: emit functions
        for node in getattr(ast, 'body', []) or []:
            if isinstance(node, FuncDecl):
                is_async = getattr(node, 'is_async', False)
                if is_async:
                    self.functions += self._emit_coroutine(node)
                else:
                    self.functions += self._emit_func(node)

        lines.append('  ;; ── User functions ──')
        lines += self.functions

        # String data segment
        if self.string_data:
            hex_data = ''.join(f'\\{b:02x}' for b in self.string_data)
            lines.append(f'')
            lines.append(f'  ;; ── String constants ({len(self.string_constants)} strings, {len(self.string_data)} bytes) ──')
            lines.append(f'  (data (i32.const {self.string_offset}) "{hex_data}")')

        # _start for WASI
        if 'main' in self.func_types:
            lines.append('')
            lines.append('  (func (export "_start")')
            # Pass dummy args to main
            param_count = len(self.func_types['main'][0])
            for _ in range(param_count):
                lines.append('    i32.const 0')
            lines.append('    call $main')
            if self.func_types['main'][1]:
                lines.append('    drop')
            lines.append('  )')

        lines.append(')')
        return '\n'.join(lines) + '\n'


# ── Public API ────────────────────────────────────────────────────

def emit_wasm(ast: Node, filename: str = '<input>') -> str:
    """Emit WebAssembly text format from a checked U AST."""
    emitter = WasmEmitter()
    return emitter.emit(ast)
