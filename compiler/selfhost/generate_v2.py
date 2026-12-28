#!/usr/bin/env python3
"""Generate compiler_v2.u from the Python compiler source using py2u convert_file.

This produces a readable, typed U translation of the u2c compiler,
using py2u's high-level AST-to-U path instead of the px_op_* bytecode path.

Usage: python3 selfhost/generate_v2.py
"""
import sys, os, re, collections

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'U', 'tools'))
import py2u

COMPILER_DIR = os.path.join(ROOT, 'U', 'compiler', 'u2c')
CODEGEN_DIR = os.path.join(ROOT, 'U', 'compiler', 'u2c', 'codegen')

# Modules to EXCLUDE from selfhost (dead code for the compiler)
EXCLUDE = {'ctcrypto.py', 'server.py', 'browser.py', 'lockfile.py',
           'publish.py', 'pubsign.py', 'modsign.py', 'registry.py',
           'py2u.py'}

# Internal module names (stripped as imports since everything is in one file)
INTERNAL = {
    'ast_nodes', 'sigs', 'tokenizer', 'diag', 'config', 'int_text',
    'json_comments', 'parser', 'schema', 'reflect', 'checks_decl',
    'ct_eval', 'regex_contract', 'exprs', 'linter', 'ctypes_map',
    'c_lex', 'emit', 'stdlib_bind', 'list_ownership', 'optimize',
    'structs', 'fibers', 'funcs', 'generator', 'wasm_emit', 'wgsl',
    'signing', 'metadata', 'u_gen', 'u_inject', 'udoc', 'package',
    'migrate', 'query', 'text_check', 'fix_c', 'fix_c_pass2',
    'browser', 'server', 'lockfile', 'modsign', 'publish', 'pubsign',
    'registry', 'relation', 'ctcrypto', 'cli', 'codegen.generator',
    'codegen.exprs', 'codegen.funcs', 'codegen.structs', 'codegen.c_lex',
    'codegen.ctypes_map', 'codegen.emit', 'codegen.stdlib_bind',
    'codegen.list_ownership', 'codegen.optimize', 'codegen.fibers',
    'codegen.wasm_emit', 'codegen.wgsl',
    '__future__', 'contextlib', 'runpy', 'ai.base', 'u2c', 'u2c.ast_nodes', '.',
    'dataclasses', 'typing', 'enum', 'abc', 'os', 'sys', 'json',
    'pathlib', 're', 'hashlib', 'base64', 'math', 'collections',
    'traceback', 'textwrap', 'shutil', 'subprocess', 'tempfile',
    'glob', 'time', 'datetime', 'functools', 'io', 'struct',
    'urllib', 'urllib.request', 'urllib.error', 'cryptography',
    'copy', 'inspect', 'itertools', 'warnings', 'argparse',
    'string', 'signal', 'socket', 'threading', 'multiprocessing',
}

# Helper function/variable names (deduplicated — keep from first module only)
HELPER_FN_NAMES = {
    'py_integer_min', 'py_integer_max', 'py_text_join', 'py_floor_quotient',
    'py_integer_modulo', 'py_integer_range', 'py_integer_range_step',
    'py_sequence_index', 're_sub', 're_match', 're_search', 're_findall',
    're_finditer', 're_split', 're_escape', 're_fullmatch', 're_compile',
    'py_str_format', 'os_path_join', 'sys_exit', 'bool',
}
HELPER_VAR_NAMES = {'re_I', 're_S', 're_MULTILINE', 'sys_stderr', 'sys_argv', 'oo', '_TM'}

# Module order: dependencies first
ORDERED_MODULES = [
    # Core types (needed by everything)
    (COMPILER_DIR, 'ast_nodes.py'),
    (COMPILER_DIR, 'sigs.py'),
    (COMPILER_DIR, 'tokenizer.py'),
    (COMPILER_DIR, 'diag.py'),
    (COMPILER_DIR, 'config.py'),
    (COMPILER_DIR, 'int_text.py'),
    (COMPILER_DIR, 'json_comments.py'),
    # Parser
    (COMPILER_DIR, 'parser.py'),
    # Type system
    (COMPILER_DIR, 'schema.py'),
    (COMPILER_DIR, 'reflect.py'),
    (COMPILER_DIR, 'checks_decl.py'),
    (COMPILER_DIR, 'ct_eval.py'),
    (COMPILER_DIR, 'regex_contract.py'),
    # Analysis
    (COMPILER_DIR, 'exprs.py'),
    (COMPILER_DIR, 'linter.py'),
    # Codegen
    (CODEGEN_DIR, 'ctypes_map.py'),
    (CODEGEN_DIR, 'c_lex.py'),
    (CODEGEN_DIR, 'emit.py'),
    (CODEGEN_DIR, 'stdlib_bind.py'),
    (CODEGEN_DIR, 'list_ownership.py'),
    (CODEGEN_DIR, 'optimize.py'),
    (CODEGEN_DIR, 'structs.py'),
    (CODEGEN_DIR, 'fibers.py'),
    (CODEGEN_DIR, 'exprs.py'),
    (CODEGEN_DIR, 'funcs.py'),
    (CODEGEN_DIR, 'generator.py'),
    (CODEGEN_DIR, 'wasm_emit.py'),
    (CODEGEN_DIR, 'wgsl.py'),
    # Tools
    (COMPILER_DIR, 'signing.py'),
    (COMPILER_DIR, 'metadata.py'),
    (COMPILER_DIR, 'u_gen.py'),
    (COMPILER_DIR, 'u_inject.py'),
    (COMPILER_DIR, 'udoc.py'),
    (COMPILER_DIR, 'package.py'),
    (COMPILER_DIR, 'migrate.py'),
    (COMPILER_DIR, 'query.py'),
    (COMPILER_DIR, 'text_check.py'),
    (COMPILER_DIR, 'fix_c.py'),
    (COMPILER_DIR, 'fix_c_pass2.py'),
    (COMPILER_DIR, 'relation.py'),
    # CLI entry
    (COMPILER_DIR, 'cli.py'),
]

def convert_module(path, filename, is_first):
    """Convert a Python module to U, stripping imports and deduplicating helpers."""
    src = open(path).read()
    u_code = py2u.convert_file(src, filename, advanced=True)

    filtered = []
    skip_body = False
    for line in u_code.split('\n'):
        s = line.strip()
        # Strip internal imports
        if s.startswith('o "'):
            mod = s[3:].rstrip('"').strip()
            if mod in INTERNAL:
                continue
        # Strip stdlib shim comments
        if s.startswith('// stdlib: from '):
            continue
        # Strip review comments
        if s.startswith('// PY2U REVIEW:'):
            continue
        # Deduplicate helpers (keep from first module only)
        if not is_first:
            if s.startswith('f '):
                fname = s.split('(')[0][2:].strip()
                if fname in HELPER_FN_NAMES:
                    skip_body = True
                    continue
            if ':' in s and not s.startswith('//') and not s.startswith('\t'):
                vname = s.split(':')[0].strip()
                if vname in HELPER_VAR_NAMES:
                    continue
            if skip_body:
                if line and line[0] == '\t':
                    continue
                skip_body = False
            if s.startswith('f py_slice_'):
                skip_body = True
                continue
        filtered.append(line)

    return '\n'.join(filtered)


def deduplicate_types(content):
    """Remove duplicate type declarations, rename codegen module types."""
    lines = content.split('\n')
    seen_types = set()
    result = []
    i = 0

    while i < len(lines):
        line = lines[i]
        s = line.strip()
        m = re.match(r'^d (\w+)', s)
        if m:
            type_name = m.group(1)
            if type_name in seen_types:
                # Find which module
                mod = 'unknown'
                for j in range(i - 1, max(0, i - 20), -1):
                    if lines[j].strip().startswith('// === module:'):
                        mod = lines[j].strip()
                        break

                if type_name in ('ExprCodegen', 'CodeGenerator') and 'codegen' in mod:
                    # Rename codegen module's version
                    new_name = 'CG_' + type_name
                    mod_end = len(lines)
                    for j in range(i + 1, len(lines)):
                        if lines[j].strip().startswith('// === module:'):
                            mod_end = j
                            break
                    for j in range(i, mod_end):
                        lines[j] = lines[j].replace(type_name + '(', new_name + '(')
                        lines[j] = lines[j].replace(type_name + '.', new_name + '.')
                        lines[j] = lines[j].replace(': ' + type_name, ': ' + new_name)
                        if lines[j].strip().startswith('d ' + type_name):
                            lines[j] = lines[j].replace('d ' + type_name, 'd ' + new_name)
                    seen_types.add(new_name)
                    result.append(lines[i])
                    i += 1
                    continue
                else:
                    # Skip duplicate (and its body)
                    i += 1
                    while i < len(lines) and lines[i] and lines[i][0] == '\t':
                        i += 1
                    if i < len(lines) and not lines[i].strip():
                        i += 1
                    continue
            seen_types.add(type_name)

        # Also fix BaseHTTPRequestHandler inheritance (Python stdlib)
        if s == 'd Handler : BaseHTTPRequestHandler':
            result.append('d Handler')
            i += 1
            continue

        result.append(lines[i])
        i += 1

    return '\n'.join(result)


def main():
    parts = []
    seen = set()
    first_module = True

    for d, f in ORDERED_MODULES:
        if f in EXCLUDE:
            continue
        path = os.path.join(d, f)
        if path in seen:
            continue
        seen.add(path)
        mod_name = f.replace('.py', '')
        u_code = convert_module(path, f, first_module)
        parts.append(f'// === module: {mod_name} ===\n{u_code}')
        first_module = False

    # Add any modules not in ordered list (excluding EXCLUDE)
    for d in [COMPILER_DIR, CODEGEN_DIR]:
        for f in sorted(os.listdir(d)):
            if f.endswith('.py') and not f.startswith('__') and not f.startswith('test'):
                if f in EXCLUDE:
                    continue
                path = os.path.join(d, f)
                if path not in seen:
                    seen.add(path)
                    mod_name = f.replace('.py', '')
                    u_code = convert_module(path, f, False)
                    parts.append(f'// === module: {mod_name} (extra) ===\n{u_code}')

    combined = '\n\n'.join(parts)

    # Add missing runtime helpers that py2u's per-module dedup might miss
    _runtime_helpers = '''
// === Runtime helpers for selfhost ===

f json_dump(data: Tree, fp: Tree, indent: I = 0, sort_keys: L = false) -> S
	// Stub — json serialization not needed for selfhost compilation
	r => ""

f u_str_join(sep: S, parts: [S], count: I = 0) -> S
	r => parts.join(sep)

f walk__collect(item: Tree, deps: Tree)
	// Stub — package dependency walker
	item == none & r => none
'''
    combined += _runtime_helpers

    # CLI main — reads a U source file and transpiles to C
    _cli_main = r'''
// === CLI entry point ===

f main(args: [S]) -> I
	source_file: S +M = ""
	output_file: S +M = ""
	i: I +M = 0
	py_loop_break_cli: L +M = false
	args.on(arg => (
		(arg == "-o") & (
			i = i + 1
			(i < args.length) & (output_file = args[i + 1])
		)
		(arg == "--help") & (
			log("Usage: u2c <source.u> [-o output.c]", sys_stderr)
			r => 0
		)
		((arg[1 + 0] != "-") && (source_file == "")) & (source_file = arg)
		i = i + 1
	))
	(source_file == "") & (
		log("Usage: u2c <source.u> [-o output.c]", sys_stderr)
		r => 1
	)
	source: S +M = Files.open(source_file, "r").read()
	result: [Tree] +M = transpile(source, source_file, false, "")
	(result == none) & (
		log("Compilation failed", sys_stderr)
		r => 1
	)
	c_source: Tree +M = result[1 + 0]
	errors: Tree +M = result[1 + 1]
	(errors != none) & (
		errors.on(err => (
			log(("  ERROR  " + err.py_str()), sys_stderr)
		))
	)
	(c_source == none) & (
		log("Compilation failed", sys_stderr)
		r => 1
	)
	(output_file != "") & (
		Files.open(output_file, "w").write(c_source.py_str())
		log(("wrote " + output_file), sys_stderr)
		r => 0
	)
	print(c_source.py_str())
	r => 0
'''
    combined += _cli_main

    # Deduplicate type declarations
    combined = deduplicate_types(combined)

    out_path = os.path.join(ROOT, 'selfhost', 'compiler_v2.u')
    with open(out_path, 'w') as f:
        f.write(combined)

    lines = combined.count('\n')
    print(f'Written {out_path}: {lines} lines')

    # Verify no duplicate types
    type_defs = re.findall(r'^d (\w+)', combined, re.MULTILINE)
    dupes = {k: v for k, v in collections.Counter(type_defs).items() if v > 1}
    if dupes:
        print(f'WARNING: duplicate types: {dupes}')
    else:
        print('No duplicate types')


if __name__ == '__main__':
    main()
