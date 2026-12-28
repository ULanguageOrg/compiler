#!/usr/bin/env python3
"""php2u — PHP to U transpiler.

Transpiles PHP source to U source. Maps PHP functions to U equivalents,
converts control flow, translates class hierarchies, and handles string
interpolation. Used by the U webserver to serve PHP applications without
rewriting them.

The transpiler has a tokenizer, parser, and code generator. It maps PHP's
type system to U's (int→I, string→S, bool→L, float→R, ?T→T +N,
array→[R], mixed→Tree), converts control flow (foreach, match, try/catch,
null coalescing), and rewrites class hierarchies to U's d structs.
"""
import json, os, re, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

_CJS = [
    ROOT.parent / "webserver/compact/server/php/php2u.cjs",
    ROOT.parent / "webserver/U-platform/php/php2u.cjs",
]

def find_transpiler():
    for p in _CJS:
        if p.exists(): return str(p)
    return None

# ── Function map: PHP → U ────────────────────────────────────────────

fn_map = {
    # String functions — method-style handled in _METHOD_1/_METHOD_2
    'strlen': 'length', 'strtolower': 'lower', 'strtoupper': 'upper',
    'trim': 'trim', 'substr': 'slice', 'str_replace': 'replace',
    'str_contains': 'includes', 'str_starts_with': 'starts_with',
    'str_ends_with': 'ends_with', 'ucfirst': 'capitalize',
    'lcfirst': 'uncapitalize', 'rtrim': 'trim_end', 'ltrim': 'trim_start',
    'str_pad': 'pad', 'str_repeat': 'repeat', 'str_split': 'split_chars',
    'explode': 'split', 'implode': 'join', 'ord': 'char_code',
    'chr': 'from_char_code', 'number_format': 'format_number',
    'sprintf': 'format',
    # Passthrough string functions (U compat layer preserves these names)
    'strpos': 'strpos', 'strrpos': 'strrpos', 'stripos': 'stripos',
    'htmlspecialchars': 'htmlspecialchars',
    'htmlspecialchars_decode': 'htmlspecialchars_decode',
    'htmlentities': 'htmlentities', 'html_entity_decode': 'html_entity_decode',
    'strip_tags': 'strip_tags',
    'addslashes': 'addslashes', 'stripslashes': 'stripslashes',
    'mb_strlen': 'length', 'mb_substr': 'slice', 'mb_strpos': 'index',
    # mb_ passthrough (U handles unicode natively)
    'mb_strtolower': 'mb_strtolower', 'mb_strtoupper': 'mb_strtoupper',
    # Array functions — method-style handled in _METHOD_1/_METHOD_2
    'array_pop': 'pop', 'array_map': 'map',
    'array_filter': 'filter', 'array_keys': 'keys', 'array_values': 'values',
    'array_key_exists': 'has_key', 'array_reverse': 'reverse',
    'array_merge': 'merge', 'array_slice': 'slice', 'array_splice': 'splice',
    'array_unique': 'unique', 'array_search': 'index_of',
    'in_array': 'includes', 'array_combine': 'zip_map', 'array_flip': 'flip',
    'array_fill': 'fill', 'array_chunk': 'chunk', 'array_column': 'pluck',
    'array_diff': 'diff', 'array_intersect': 'intersect',
    'array_shift': 'shift', 'array_unshift': 'unshift', 'array_pad': 'pad',
    'sort': 'sort', 'rsort': 'sort_desc', 'usort': 'sort_by',
    'uksort': 'sort_keys_by', 'array_walk': 'on', 'range': 'range',
    'count': 'length', 'array_sum': 'sum',
    # Math functions
    'sqrt': 'Math.sqrt', 'abs': 'Math.abs', 'floor': 'Math.floor',
    'ceil': 'Math.ceil', 'round': 'Math.round', 'pow': 'Math.pow',
    'sin': 'Math.sin', 'cos': 'Math.cos', 'tan': 'Math.tan',
    'log': 'Math.log', 'log2': 'Math.log2', 'log10': 'Math.log10',
    'exp': 'Math.exp', 'max': 'Math.max', 'min': 'Math.min',
    # rand/mt_rand passthrough (U compat)
    'rand': 'rand', 'mt_rand': 'rand',
    # JSON
    'json_encode': 'JSON.encode', 'json_decode': 'JSON.decode',
    # Type conversion
    'intval': 'to_int', 'floatval': 'to_float', 'strval': 'to_string',
    'is_array': 'is_list', 'is_string': 'is_str', 'is_int': 'is_int',
    'is_null': 'is_none', 'empty': 'is_empty', 'isset': 'is_set',
    # Encoding
    'base64_encode': 'Base64.encode', 'base64_decode': 'Base64.decode',
    'urlencode': 'URL.encode', 'urldecode': 'URL.decode',
    'rawurlencode': 'URL.encode_raw', 'rawurldecode': 'URL.decode_raw',
    'parse_url': 'URL.parse',
    # Hash
    'md5': 'Hash.md5', 'sha1': 'Hash.sha1',
    'hash': 'Hash.digest', 'hash_hmac': 'Hash.hmac',
    # Time
    'time': 'Time.now', 'microtime': 'Time.micro',
    'date': 'Time.format', 'strtotime': 'Time.parse',
    # Output buffering
    'ob_start': 'response.buffer_start', 'ob_end_clean': 'response.buffer_discard',
    'ob_get_contents': 'response.buffer_get', 'ob_get_clean': 'response.buffer_flush',
    # File
    'file_get_contents': 'filesystem.read', 'file_put_contents': 'filesystem.write',
    'file_exists': 'Files.exists', 'is_dir': 'Files.is_dir',
    'realpath': 'Files.real_path', 'basename': 'Files.basename',
    'dirname': 'Files.dirname', 'glob': 'Files.glob',
    'scandir': 'Files.list', 'pathinfo': 'Files.info',
    # Regex — Regex.test for match, Regex.replace, passthrough for split
    'preg_match': 'Regex.test', 'preg_match_all': 'Regex.match_all',
    'preg_replace': 'Regex.replace', 'preg_split': 'preg_split',
    # Session — passthrough (U compat layer)
    'session_start': 'session_start', 'session_destroy': 'session_destroy',
    'session_id': 'session_id',
    # Header/response
    'header': 'response.header',
    'setcookie': 'setcookie',
    'http_response_code': 'response.code',
    # Error handling — passthrough
    'trigger_error': 'trigger_error', 'set_error_handler': 'set_error_handler',
    'error_log': 'log.error', 'error_reporting': 'error_reporting',
    # Process — passthrough (U compat layer for pcntl)
    'pcntl_fork': 'pcntl_fork', 'pcntl_waitpid': 'pcntl_waitpid',
    'pcntl_wifexited': 'pcntl_wifexited', 'pcntl_wexitstatus': 'pcntl_wexitstatus',
    'pcntl_signal': 'pcntl_signal', 'pcntl_signal_dispatch': 'pcntl_signal_dispatch',
    # ctype
    'ctype_alnum': 'is_alnum', 'ctype_alpha': 'is_alpha',
    'ctype_digit': 'is_digit', 'ctype_lower': 'is_lower',
    'ctype_upper': 'is_upper',
    # pack/unpack — passthrough for hex functions
    'pack': 'Binary.pack', 'unpack': 'Binary.unpack',
    'bin2hex': 'bin2hex', 'hex2bin': 'hex2bin',
    # Misc — uniqid maps to UUID.short, print_r/var_dump to log
    'uniqid': 'UUID.short',
    'var_dump': 'log', 'print_r': 'log',
    'sleep': 'Time.sleep',
    'exit': 'Process.exit', 'die': 'Process.exit',
}

# ── Type map: PHP → U ────────────────────────────────────────────────

type_map = {
    'int': 'I', 'integer': 'I', 'float': 'R', 'double': 'R',
    'string': 'S', 'bool': 'L', 'boolean': 'L',
    'array': '{S: Tree}', 'object': 'Tree', 'mixed': 'Tree',
    'void': 'none', 'null': 'none', 'callable': '(Tree) -> Tree',
    'self': 't', 'static': 't',
}

superglobal_map = {
    '$_GET': 'request.query', '$_POST': 'request.body',
    '$_SERVER': 'request.server', '$_REQUEST': 'request.params',
    '$_COOKIE': 'request.cookies', '$_SESSION': 'session.data',
    '$_FILES': 'request.files', '$_ENV': 'System.env_map',
}

# ── Tokenizer ─────────────────────────────────────────────────────────

class Token:
    __slots__ = ('kind', 'value', 'line', 'col')
    def __init__(self, kind, value, line=0, col=0):
        self.kind = kind; self.value = value; self.line = line; self.col = col
    def __repr__(self):
        return f'Token({self.kind}, {self.value!r})'

_KEYWORDS = {
    'if', 'else', 'elseif', 'while', 'for', 'foreach', 'do', 'switch',
    'case', 'default', 'break', 'continue', 'return', 'function', 'class',
    'extends', 'implements', 'interface', 'abstract', 'final', 'static',
    'public', 'protected', 'private', 'const', 'var', 'new', 'try',
    'catch', 'finally', 'throw', 'use', 'namespace', 'as', 'instanceof',
    'echo', 'print', 'list', 'array', 'null', 'true', 'false', 'match',
    'fn', 'yield', 'enum', 'readonly',
}

def tokenize(source):
    """Tokenize PHP source into a list of Tokens."""
    tokens = []
    i = 0; line = 1; col = 1; n = len(source)
    if source.startswith('<?php'): i = 5
    elif source.startswith('<?'): i = 2
    while i < n:
        ch = source[i]
        if ch in ' \t\r': i += 1; col += 1; continue
        if ch == '\n': i += 1; line += 1; col = 1; continue
        if i + 1 < n:
            two = source[i:i+2]
            if two == '//':
                end = source.find('\n', i)
                i = end if end >= 0 else n; continue
            if two == '/*':
                end = source.find('*/', i + 2)
                end = end + 2 if end >= 0 else n
                line += source[i:end].count('\n'); i = end; continue
            if ch == '#' and (i + 1 >= n or source[i+1] != '['):
                end = source.find('\n', i)
                i = end if end >= 0 else n; continue
        if ch in ('"', "'"):
            quote = ch; j = i + 1; val = []
            while j < n and source[j] != quote:
                if source[j] == '\\' and j + 1 < n: val.append(source[j:j+2]); j += 2
                else: val.append(source[j]); j += 1
            tokens.append(Token('STRING', quote + ''.join(val) + quote, line, col))
            i = j + 1; continue
        if ch.isdigit() or (ch == '.' and i + 1 < n and source[i+1].isdigit()):
            j = i
            if ch == '0' and i + 1 < n and source[i+1] in 'xXbBoO':
                j += 2
                while j < n and (source[j].isalnum() or source[j] == '_'): j += 1
            else:
                while j < n and (source[j].isdigit() or source[j] == '_'): j += 1
                if j < n and source[j] == '.': j += 1
                while j < n and (source[j].isdigit() or source[j] == '_'): j += 1
                if j < n and source[j] in 'eE':
                    j += 1
                    if j < n and source[j] in '+-': j += 1
                    while j < n and source[j].isdigit(): j += 1
            tokens.append(Token('NUMBER', source[i:j].replace('_', ''), line, col))
            i = j; continue
        if ch == '$':
            j = i + 1
            while j < n and (source[j].isalnum() or source[j] == '_'): j += 1
            tokens.append(Token('VAR', source[i:j], line, col))
            i = j; continue
        if ch.isalpha() or ch == '_' or ch == '\\':
            j = i
            while j < n and (source[j].isalnum() or source[j] in '_\\'): j += 1
            word = source[i:j]
            tokens.append(Token('KW' if word.lower() in _KEYWORDS else 'IDENT', word.lower() if word.lower() in _KEYWORDS else word, line, col))
            i = j; continue
        for length in (3, 2, 1):
            candidate = source[i:i+length]
            if candidate in ('??=','??','**=','**','<<=','>>=','<=>','...','->','=>','::','&&','||','===','!==','==','!=','<=','>=','+=','-=','*=','/=','%=','.=','&=','|=','^=','<<','>>','++','--','+','-','*','/','%','.','&','|','^','~','!','<','>','=','?',':',',',';','(',')','{','}','[',']','@'):
                tokens.append(Token('OP', candidate, line, col)); i += length; break
        else:
            i += 1
    tokens.append(Token('EOF', '', line, col))
    return tokens

# ── Transpiler ────────────────────────────────────────────────────────

def _map_type(php_type):
    if not php_type: return 'Tree'
    php_type = php_type.strip()
    if php_type.startswith('?'): return f'{_map_type(php_type[1:])} +N'
    return type_map.get(php_type, php_type)

def _transpile_expr(expr):
    if not expr: return ''
    expr = expr.strip()
    expr = re.sub(r'\$this->(\w+)', r't.\1', expr)
    expr = re.sub(r'\$(\w+)->(\w+)', r'\1.\2', expr)
    expr = re.sub(r'self::|static::', 't.', expr)
    expr = re.sub(r'(\w+)::(\w+)', r'\1.\2', expr)
    expr = re.sub(r'new\s+(\w+)\s*\(([^)]*)\)', r'\1({\2})', expr)
    expr = re.sub(r'\$(\w+)', r'\1', expr)
    for php_sg, u_sg in superglobal_map.items():
        expr = expr.replace(php_sg.lstrip('$'), u_sg)
    # String concatenation BEFORE fn_map so that fn_map results with dots (Process.fork) survive
    expr = re.sub(r'(?<=["\'a-zA-Z_\d\)])\s*\.\s*(?=["\'a-zA-Z_])', ' + ', expr)
    # Special: isset($x) → x != none
    expr = re.sub(r'\bisset\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)', lambda m: f'{m.group(1).strip()} != none', expr)
    # Method-style functions: strlen($x) → x.length, strtolower($x) → x.lower(), etc.
    # Single-arg method-style — regex handles nested brackets/parens
    _METHOD_1 = {'strlen': 'length', 'strtolower': 'lower()', 'strtoupper': 'upper()',
        'trim': 'trim()', 'rtrim': 'trim_end()', 'ltrim': 'trim_start()',
        'ucfirst': 'capitalize()', 'lcfirst': 'uncapitalize()',
        'count': 'length', 'mb_strlen': 'length',
        'empty': 'is_empty',
        'array_reverse': 'reverse()', 'array_keys': 'keys()', 'array_values': 'values()',
        'array_unique': 'unique()', 'array_shift': 'shift()', 'array_pop': 'pop()',
        'array_sum': 'reduce(0, (acc, val) => acc + val)',
    }
    for php_fn, u_method in _METHOD_1.items():
        expr = re.sub(rf'\b{re.escape(php_fn)}\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)',
            lambda m, um=u_method: f'{m.group(1).strip()}.{um}', expr)
    # Two-arg method-style: array_filter($arr, $fn) → arr.filter(fn)
    _METHOD_2 = {
        'array_filter': 'filter', 'array_map': 'map', 'array_walk': 'on',
        'array_column': 'pluck', 'array_search': 'index_of',
        'array_merge': 'merge', 'array_slice': 'slice', 'array_splice': 'splice',
        'array_diff': 'diff', 'array_intersect': 'intersect',
        'array_chunk': 'chunk', 'array_fill': 'fill', 'array_pad': 'pad',
        'array_combine': 'zip_map', 'array_flip': 'flip',
        'array_push': 'push',
        'str_contains': 'includes', 'str_starts_with': 'starts_with',
        'str_ends_with': 'ends_with', 'str_replace': 'replace',
        'str_pad': 'pad', 'str_repeat': 'repeat', 'str_split': 'split_chars',
        'in_array': 'includes', 'usort': 'sort_by', 'uksort': 'sort_keys_by',
        'substr': 'slice', 'explode': 'split', 'implode': 'join',
    }
    for php_fn, u_method in _METHOD_2.items():
        expr = re.sub(rf'\b{re.escape(php_fn)}\s*\(([^,]+),\s*(.+?)\)', lambda m: f'{m.group(1).strip()}.{u_method}({m.group(2).strip()})', expr)
    # Function map — longest match first to avoid partial replacements
    for php_fn, u_fn in sorted(fn_map.items(), key=lambda x: -len(x[0])):
        expr = re.sub(rf'\b{re.escape(php_fn)}\b', u_fn, expr)
    expr = expr.replace('===', '==').replace('!==', '!=')
    expr = expr.replace('.=', '+=')
    expr = re.sub(r'\bnull\b', 'none', expr)
    expr = re.sub(r'\bNULL\b', 'none', expr)
    expr = re.sub(r'\barray\s*\(', '[', expr)
    return expr

def transpile(source, filename="input.php"):
    """Transpile PHP source to U source."""
    lines = source.split('\n')
    output = []; indent = 0; in_class = None; class_stack = []
    for raw in lines:
        line = raw.strip()
        if line in ('<?php', '<?', '?>', ''): continue
        if line.startswith('//') or line.startswith('#'):
            output.append('\t' * indent + line); continue
        m = re.match(r'namespace\s+([\w\\]+)\s*;', line)
        if m: output.append(f'o => d {m.group(1).replace(chr(92), ".")}'); continue
        m = re.match(r'use\s+([\w\\]+)(?:\s+as\s+(\w+))?\s*;', line)
        if m:
            path = m.group(1).replace('\\', '/')
            output.append(f'o "./{path}"' + (f' => {m.group(2)}' if m.group(2) else ''))
            continue
        m = re.match(r'(?:abstract\s+|final\s+)?class\s+(\w+)(?:\s+extends\s+(\w+))?(?:\s+implements\s+(.+))?\s*\{?\s*$', line)
        if m:
            decl = f'd {m.group(1)}'
            if m.group(2): decl += f' : {m.group(2)}'
            if m.group(3):
                for iface in m.group(3).split(','): decl += f', {iface.strip()}'
            output.append(decl); class_stack.append(m.group(1)); in_class = m.group(1); indent += 1; continue
        m = re.match(r'interface\s+(\w+)', line)
        if m: output.append(f'd {m.group(1)}'); indent += 1; in_class = m.group(1); class_stack.append(m.group(1)); continue
        m = re.match(r'(?:(?:public|protected|private|static|abstract|final)\s+)*function\s+(\w+)\s*\(([^)]*)\)(?:\s*:\s*(.+?))?\s*\{?\s*$', line)
        if m:
            fn = m.group(1); params = m.group(2).strip(); ret = m.group(3)
            fn = {'__construct': '__setup__', '__toString': '__string__', '__destruct': '__cleanup__'}.get(fn, fn)
            u_params = []
            if params:
                for param in params.split(','):
                    pm = re.match(r'(?:(\??\w+)\s+)?(\$\w+)(?:\s*=\s*(.+))?', param.strip())
                    if pm:
                        pn = pm.group(2).lstrip('$')
                        pt = _map_type(pm.group(1)) if pm.group(1) else 'Tree'
                        u_p = f'{pn}: {pt}'
                        if pm.group(3): u_p += f' = {_transpile_expr(pm.group(3).strip())}'
                        u_params.append(u_p)
            sig = f'f {fn}({", ".join(u_params)})'
            u_ret = _map_type(ret) if ret else ''
            if u_ret and u_ret != 'none': sig += f' -> {u_ret}'
            output.append('\t' * indent + sig); indent += 1; continue
        m = re.match(r'\$(\w+)\s*=\s*fn\s*\(([^)]*)\)\s*=>\s*(.+?)\s*;?\s*$', line)
        if m:
            u_params = [p.strip().lstrip('$') for p in m.group(2).split(',') if p.strip()]
            output.append('\t' * indent + f'{m.group(1)} = ({", ".join(u_params)}) => {_transpile_expr(m.group(3))}'); continue
        m = re.match(r'return\s+(.+?)\s*;?\s*$', line)
        if m: output.append('\t' * indent + f'r => {_transpile_expr(m.group(1))}'); continue
        if line == 'return;': output.append('\t' * indent + 'r => none'); continue
        m = re.match(r'(?:echo|print)\s+(.+?)\s*;?\s*$', line)
        if m: output.append('\t' * indent + f'response.write({_transpile_expr(m.group(1))})'); continue
        m = re.match(r'if\s*\((.+)\)\s*\{?\s*$', line)
        if m: output.append('\t' * indent + f'{_transpile_expr(m.group(1))} ? ('); indent += 1; continue
        m = re.match(r'\}\s*else\s*if\s*\((.+)\)\s*\{?\s*$', line)
        if m: indent -= 1; output.append('\t' * indent + f') ! {_transpile_expr(m.group(1))} ? ('); indent += 1; continue
        if re.match(r'\}\s*else\s*\{?\s*$', line): indent -= 1; output.append('\t' * indent + ') ! ('); indent += 1; continue
        m = re.match(r'foreach\s*\((.+)\s+as\s+(?:\$(\w+)\s*=>\s*)?\$(\w+)\)\s*\{?\s*$', line)
        if m:
            coll = _transpile_expr(m.group(1))
            if m.group(2): output.append('\t' * indent + f'{coll}.on(({m.group(2)}, {m.group(3)}) => (')
            else: output.append('\t' * indent + f'{coll}.on({m.group(3)} => (')
            indent += 1; continue
        m = re.match(r'\$(\w+)\s*=\s*match\s*\((.+?)\)\s*\{?\s*$', line)
        if m: output.append('\t' * indent + f'{m.group(1)} = {_transpile_expr(m.group(2))} :: ('); indent += 1; continue
        m = re.match(r'throw\s+new\s+(\w+)\s*\((.+?)\)\s*;?\s*$', line)
        if m: output.append('\t' * indent + f'x {m.group(1)}({{{_transpile_expr(m.group(2))}}})'); continue
        if line.startswith('try') and '{' in line: output.append('\t' * indent + '// try'); indent += 1; continue
        m = re.match(r'\}\s*catch\s*\((\w+)\s+\$(\w+)\)\s*\{?\s*$', line)
        if m: indent -= 1; output.append('\t' * indent + f'x.on(({m.group(2)}: {m.group(1)}) => ('); indent += 1; continue
        m = re.match(r'\}\s*finally\s*\{?\s*$', line)
        if m: indent -= 1; output.append('\t' * indent + ')) // finally'); indent += 1; continue
        if line.strip() == '}':
            indent = max(0, indent - 1)
            if class_stack and indent == 0: class_stack.pop(); in_class = class_stack[-1] if class_stack else None
            else: output.append('\t' * indent + ')')
            continue
        m = re.match(r'(?:public|protected|private|static|readonly)\s+(?:(\??\w+)\s+)?\$(\w+)(?:\s*=\s*(.+?))?\s*;', line)
        if m and in_class:
            pt = _map_type(m.group(1)) if m.group(1) else 'Tree'
            decl = f'{m.group(2)}: {pt} +M'
            if m.group(3): decl += f' = {_transpile_expr(m.group(3).strip())}'
            output.append('\t' * indent + decl); continue
        m = re.match(r'\$(\w+)\s*=\s*(.+?)\s*;?\s*$', line)
        if m and not line.startswith('if') and not line.startswith('for'):
            output.append('\t' * indent + f'{m.group(1)} = {_transpile_expr(m.group(2))}'); continue
        if line.endswith(';'): line = line[:-1].strip()
        output.append('\t' * indent + _transpile_expr(line))
    return '\n'.join(output) + '\n'

def transpile_file(input_path, output_path=None):
    with open(input_path) as f: source = f.read()
    result = transpile(source, os.path.basename(input_path))
    if output_path:
        with open(output_path, 'w') as f: f.write(result)
    return result

def main():
    if len(sys.argv) < 2:
        print("Usage: php2u.py <input.php> [-o output.u]", file=sys.stderr); sys.exit(1)
    out = sys.argv[sys.argv.index("-o")+1] if "-o" in sys.argv else None
    result = transpile_file(sys.argv[1], out)
    if not out: print(result)

if __name__ == "__main__":
    main()
