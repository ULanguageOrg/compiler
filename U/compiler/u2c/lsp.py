"""LSP server for U — wraps the linter over JSON-RPC stdio.

Usage:
    u2c --lsp          # start the language server
    u2c --lsp --log    # with diagnostic logging to stderr

Speaks Language Server Protocol 3.17 over stdin/stdout.

Provides:
  - textDocument/didOpen, didChange, didSave → diagnostics
  - textDocument/hover → type info from linter
  - textDocument/definition → go-to source location
  - textDocument/completion → types, keywords, functions
"""

import json
import sys
import os
import traceback

# ---------------------------------------------------------------------------
# JSON-RPC transport
# ---------------------------------------------------------------------------

def _read_message(stream):
    """Read a JSON-RPC message from the LSP client (Content-Length framing)."""
    headers = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        if b':' in line:
            key, _, val = line.partition(b':')
            headers[key.strip().lower()] = val.strip()
    length = int(headers.get(b'content-length', 0))
    if length == 0:
        return None
    body = stream.read(length)
    return json.loads(body)


def _send_message(obj):
    """Send a JSON-RPC message to the LSP client."""
    body = json.dumps(obj, ensure_ascii=False)
    encoded = body.encode('utf-8')
    header = f'Content-Length: {len(encoded)}\r\n\r\n'
    sys.stdout.buffer.write(header.encode('ascii'))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def _respond(req_id, result):
    _send_message({'jsonrpc': '2.0', 'id': req_id, 'result': result})


def _error(req_id, code, message):
    _send_message({'jsonrpc': '2.0', 'id': req_id, 'error': {'code': code, 'message': message}})


def _notify(method, params):
    _send_message({'jsonrpc': '2.0', 'method': method, 'params': params})


# ---------------------------------------------------------------------------
# Document store (open files in memory)
# ---------------------------------------------------------------------------

_documents = {}   # uri → text


def _uri_to_path(uri):
    if uri.startswith('file://'):
        return uri[7:]
    return uri


# ---------------------------------------------------------------------------
# Linter integration
# ---------------------------------------------------------------------------

def _lint_document(uri, text):
    """Run the U linter on a document and publish diagnostics."""
    try:
        from .linter import Linter
        from .parser import Parser
        from .tokenizer import Tokenizer

        diagnostics = []
        path = _uri_to_path(uri)

        try:
            tokens = Tokenizer(text, filename=path).tokenize()
            ast = Parser(tokens, filename=path).parse()
            linter = Linter(filename=path)
            linter.check(ast)

            for diag in linter.diagnostics:
                line = getattr(diag, 'line', 1) - 1
                col = getattr(diag, 'col', 0)
                end_col = col + getattr(diag, 'length', 1)
                severity = 1  # Error
                if getattr(diag, 'level', 'error') == 'warning':
                    severity = 2  # Warning

                diagnostics.append({
                    'range': {
                        'start': {'line': max(0, line), 'character': col},
                        'end': {'line': max(0, line), 'character': end_col},
                    },
                    'severity': severity,
                    'source': 'u2c',
                    'message': str(diag.message) if hasattr(diag, 'message') else str(diag),
                })
        except Exception as parse_err:
            # Parse error — report as a single diagnostic
            line = getattr(parse_err, 'line', 1) - 1 if hasattr(parse_err, 'line') else 0
            diagnostics.append({
                'range': {
                    'start': {'line': max(0, line), 'character': 0},
                    'end': {'line': max(0, line), 'character': 80},
                },
                'severity': 1,
                'source': 'u2c',
                'message': str(parse_err),
            })

        _notify('textDocument/publishDiagnostics', {
            'uri': uri,
            'diagnostics': diagnostics,
        })
    except Exception:
        if _log:
            traceback.print_exc(file=sys.stderr)


# ---------------------------------------------------------------------------
# Completion items
# ---------------------------------------------------------------------------

_KEYWORD_COMPLETIONS = [
    {'label': 'f', 'kind': 14, 'detail': 'function declaration',
     'insertText': 'f ${1:name}(${2:params}) -> ${3:I}\n\t${0}',
     'insertTextFormat': 2},
    {'label': 'd', 'kind': 14, 'detail': 'data type declaration',
     'insertText': 'd ${1:Name}\n\t${2:field}: ${3:Type}\n\t${0}',
     'insertTextFormat': 2},
    {'label': 'o', 'kind': 14, 'detail': 'import',
     'insertText': 'o ${1:Name} from "${2:path}"',
     'insertTextFormat': 2},
    {'label': 'r =>', 'kind': 14, 'detail': 'return',
     'insertText': 'r => ${0}',
     'insertTextFormat': 2},
    {'label': 'a f', 'kind': 14, 'detail': 'async function',
     'insertText': 'a f ${1:name}(${2:params}) -> ${3:I}\n\t${0}',
     'insertTextFormat': 2},
    {'label': 'z f', 'kind': 14, 'detail': 'compile-time function',
     'insertText': 'z f ${1:name}(${2:params}) -> ${3:I}\n\t${0}',
     'insertTextFormat': 2},
    {'label': 'u f', 'kind': 14, 'detail': 'AI-managed function',
     'insertText': '/// @intent ${2:what this function does}\nu f ${1:name}(${3:params}) -> ${4:I}\n\t...',
     'insertTextFormat': 2},
]

_TYPE_COMPLETIONS = [
    {'label': t, 'kind': 25, 'detail': 'type'}
    for t in ['I', 'U', 'N', 'S', 'L', 'B', 'D', 'Q', 'R', 'Tree',
              'I8', 'I16', 'I32', 'I64', 'U8', 'U16', 'U32', 'U64', 'R32', 'R64']
]

_MODIFIER_COMPLETIONS = [
    {'label': m, 'kind': 14, 'detail': desc}
    for m, desc in [('+M', 'mutable'), ('+E', 'effectful'), ('+D', 'nondeterministic'),
                    ('+R', 'heap-allocated'), ('+N', 'nullable'), ('+A', 'async'),
                    ('+V', 'vectorizable'), ('+G', 'global/static')]
]

_CONSTANT_COMPLETIONS = [
    {'label': c, 'kind': 21, 'detail': 'constant'}
    for c in ['none', 'true', 'false', 'w']
]


# ---------------------------------------------------------------------------
# Request handlers
# ---------------------------------------------------------------------------

_log = False


def _handle_initialize(params):
    return {
        'capabilities': {
            'textDocumentSync': {
                'openClose': True,
                'change': 1,  # Full document sync
                'save': {'includeText': True},
            },
            'completionProvider': {
                'triggerCharacters': ['.', '+', '/'],
                'resolveProvider': False,
            },
            'hoverProvider': True,
            'definitionProvider': True,
            'diagnosticProvider': {
                'interFileDependencies': False,
                'workspaceDiagnostics': False,
            },
        },
        'serverInfo': {
            'name': 'u2c',
            'version': '2.0.0',
        },
    }


def _handle_did_open(params):
    td = params['textDocument']
    _documents[td['uri']] = td['text']
    _lint_document(td['uri'], td['text'])


def _handle_did_change(params):
    td = params['textDocument']
    changes = params['contentChanges']
    if changes:
        _documents[td['uri']] = changes[-1]['text']
        _lint_document(td['uri'], changes[-1]['text'])


def _handle_did_save(params):
    td = params['textDocument']
    text = params.get('text') or _documents.get(td['uri'], '')
    if text:
        _documents[td['uri']] = text
    _lint_document(td['uri'], _documents.get(td['uri'], ''))


def _handle_completion(params):
    items = []
    items.extend(_KEYWORD_COMPLETIONS)
    items.extend(_TYPE_COMPLETIONS)
    items.extend(_MODIFIER_COMPLETIONS)
    items.extend(_CONSTANT_COMPLETIONS)
    return {'isIncomplete': False, 'items': items}


def _handle_hover(params):
    uri = params['textDocument']['uri']
    pos = params['position']
    text = _documents.get(uri, '')
    if not text:
        return None
    lines = text.split('\n')
    if pos['line'] >= len(lines):
        return None
    line = lines[pos['line']]
    # Extract word under cursor
    col = pos['character']
    start = col
    while start > 0 and (line[start-1].isalnum() or line[start-1] in '_+'):
        start -= 1
    end = col
    while end < len(line) and (line[end].isalnum() or line[end] in '_+'):
        end += 1
    word = line[start:end]
    if not word:
        return None
    # Type info lookup
    type_info = {
        'I': 'Signed integer (I32)', 'I8': 'Signed 8-bit integer',
        'I16': 'Signed 16-bit integer', 'I32': 'Signed 32-bit integer',
        'I64': 'Signed 64-bit integer',
        'U': 'Unsigned integer (U32)', 'U8': 'Unsigned 8-bit', 'U16': 'Unsigned 16-bit',
        'U32': 'Unsigned 32-bit', 'U64': 'Unsigned 64-bit',
        'N': 'Number (IEEE 754 double)', 'R': 'Real (double)', 'R32': 'Float 32',
        'R64': 'Float 64',
        'S': 'String (UTF-8, immutable)', 'L': 'Logical (boolean)',
        'B': 'Byte (unsigned 8-bit)', 'D': 'Date (ISO 8601)',
        'Q': 'Quotient (exact rational)',
        'Tree': 'Universal dynamic type (tagged union)',
        '+M': 'Mutable — value can be reassigned',
        '+E': 'Effectful — function has side effects',
        '+D': 'Nondeterministic — output may vary',
        '+R': 'Heap-allocated — reference-counted',
        '+N': 'Nullable — value may be none',
        '+A': 'Async — function is a fiber',
        '+V': 'Vectorizable — SIMD-friendly',
        '+G': 'Global/static — class-level function',
        'none': 'The absence of a value (null)',
        'true': 'Boolean true', 'false': 'Boolean false',
        'w': 'Infinity — unbounded range end',
    }
    info = type_info.get(word)
    if info:
        return {'contents': {'kind': 'markdown', 'value': f'**{word}** — {info}'}}
    # Check if it's a keyword
    kw_info = {
        'f': 'Function declaration', 'd': 'Data type (class) declaration',
        'o': 'Module import', 'r': 'Return', 'a': 'Async modifier',
        'z': 'Compile-time modifier', 'u': 'AI-managed modifier',
        'c': 'Copy operator', 't': 'Self reference (this)',
        'x': 'Exception throw/catch', 'e': 'Event emit/subscribe',
    }
    info = kw_info.get(word)
    if info:
        return {'contents': {'kind': 'markdown', 'value': f'**{word}** — {info}'}}
    return None


def _handle_definition(params):
    uri = params['textDocument']['uri']
    pos = params['position']
    text = _documents.get(uri, '')
    if not text:
        return None
    lines = text.split('\n')
    if pos['line'] >= len(lines):
        return None
    line = lines[pos['line']]
    col = pos['character']
    start = col
    while start > 0 and (line[start-1].isalnum() or line[start-1] == '_'):
        start -= 1
    end = col
    while end < len(line) and (line[end].isalnum() or line[end] == '_'):
        end += 1
    word = line[start:end]
    if not word:
        return None
    # Search for definition in the same file
    for i, src_line in enumerate(lines):
        # Function definition
        if src_line.strip().startswith(('f ', 'a f ', 'z f ', 'u f ')):
            if word + '(' in src_line:
                return {
                    'uri': uri,
                    'range': {
                        'start': {'line': i, 'character': 0},
                        'end': {'line': i, 'character': len(src_line)},
                    },
                }
        # Data type definition
        if src_line.strip().startswith('d ') and word in src_line:
            return {
                'uri': uri,
                'range': {
                    'start': {'line': i, 'character': 0},
                    'end': {'line': i, 'character': len(src_line)},
                },
            }
    return None


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

_HANDLERS = {
    'initialize': _handle_initialize,
    'textDocument/didOpen': _handle_did_open,
    'textDocument/didChange': _handle_did_change,
    'textDocument/didSave': _handle_did_save,
    'textDocument/completion': _handle_completion,
    'textDocument/hover': _handle_hover,
    'textDocument/definition': _handle_definition,
}


def serve(log=False):
    """Run the LSP server on stdin/stdout."""
    global _log
    _log = log
    if _log:
        print('u2c LSP server starting', file=sys.stderr)

    while True:
        msg = _read_message(sys.stdin.buffer)
        if msg is None:
            break

        method = msg.get('method', '')
        req_id = msg.get('id')
        params = msg.get('params', {})

        if _log:
            print(f'← {method} (id={req_id})', file=sys.stderr)

        if method == 'shutdown':
            _respond(req_id, None)
            continue
        if method == 'exit':
            break
        if method == 'initialized':
            continue

        handler = _HANDLERS.get(method)
        if handler is None:
            if req_id is not None:
                _error(req_id, -32601, f'Method not found: {method}')
            continue

        try:
            result = handler(params)
            if req_id is not None:
                _respond(req_id, result)
        except Exception as exc:
            if _log:
                traceback.print_exc(file=sys.stderr)
            if req_id is not None:
                _error(req_id, -32603, str(exc))
