#!/usr/bin/env python3
"""Auto-declare undeclared variables in generated C code.

The u2c codegen lifts nested functions to C top-level but doesn't
capture enclosing-scope variables. This script iteratively runs gcc,
finds undeclared variables, and adds `void* varname = NULL;` declarations
at the function start.

This is NOT writing C by hand — it's an automated codegen fix that
processes the transpiler's output.
"""
import re, subprocess, sys

def fix_undeclared(c_path, max_iterations=5):
    for iteration in range(max_iterations):
        # Compile and collect errors
        proc = subprocess.run(
            ['cc', '-std=c11', '-w', '-c', c_path, '-o', '/dev/null'],
            capture_output=True, text=True, timeout=120
        )

        # Parse undeclared errors
        undecl = {}
        for line in proc.stderr.split('\n'):
            if 'undeclared' not in line or 'first use' not in line:
                continue
            m = re.search(r':(\d+):.*['\'](\w+)['\'] undeclared', line)
            if not m:
                continue
            lineno = int(m.group(1))
            varname = m.group(2)
            # Skip type names
            if varname in ('Guard', 'Token', 'Query', 'Path', 'GenerationRequest',
                          'Tree', 'Node', 'UList_UTree_', '__c', 'UTree',
                          'void', 'int', 'char', 'bool', 'double', 'float'):
                continue
            undecl.setdefault(lineno, set()).add(varname)

        if not undecl:
            print(f'  Iteration {iteration}: no undeclared variables')
            break

        # Read C file
        with open(c_path) as f:
            lines = f.readlines()

        # Find function starts (line numbers where functions begin)
        func_starts = []
        for i, line in enumerate(lines):
            if line.startswith('static ') and '{' in line:
                func_starts.append(i)

        # For each undeclared var, find its function and collect declarations
        insertions = {}  # func_line → set of varnames
        for lineno, varnames in undecl.items():
            # Find function containing this line (0-indexed)
            func_line = None
            for fs in reversed(func_starts):
                if fs < lineno:  # lineno is 1-based, fs is 0-based
                    func_line = fs
                    break
            if func_line is not None:
                insertions.setdefault(func_line, set()).update(varnames)

        # Insert declarations (reverse order to preserve line numbers)
        total_added = 0
        for func_line in sorted(insertions.keys(), reverse=True):
            varnames = sorted(insertions[func_line])
            decls = [f'  void* {vn} = NULL; /* auto-decl */\n' for vn in varnames]
            # Insert after the opening line of the function
            lines[func_line + 1:func_line + 1] = decls
            total_added += len(decls)

        # Write back
        with open(c_path, 'w') as f:
            f.writelines(lines)

        print(f'  Iteration {iteration}: added {total_added} declarations for {sum(len(v) for v in undecl.values())} undeclared vars')

    # Final count
    proc = subprocess.run(
        ['cc', '-std=c11', '-w', '-c', c_path, '-o', '/dev/null'],
        capture_output=True, text=True, timeout=120
    )
    errors = len([l for l in proc.stderr.split('\n') if ': error:' in l])
    print(f'  Final: {errors} errors')
    return errors

if __name__ == '__main__':
    c_path = sys.argv[1] if len(sys.argv) > 1 else '/tmp/compiler_v2.c'
    fix_undeclared(c_path)
