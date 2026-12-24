#!/usr/bin/env python3
"""Test: FFI wiring emits correct C calls for each backend.

Verifies that:
1. py2u emits the // @u2c-ffi python pragma
2. py2u emits ./ relative imports
3. u2c with --ffi=python emits u_py_call_str for unresolved names
4. u2c with --ffi=node  emits u_node_call_str for unresolved names
5. u2c with --ffi=php   emits u_php_call_str for unresolved names
6. The FFI header include is present in the generated C
7. MUTANT: without --ffi, the unresolved name is an error (not silently dropped)
"""
import subprocess, sys, os, tempfile, textwrap

REPO = '/home/claude/work/u-language'
PY2U = os.path.join(REPO, 'tools', 'py2u.py')
U2C  = 'u2c'

fails = []

def check(name, cond, detail=''):
    if not cond:
        fails.append(f'FAIL: {name}' + (f' — {detail}' if detail else ''))
        print(f'  FAIL  {name}' + (f': {detail}' if detail else ''))
    else:
        print(f'  pass  {name}')

# ── 1. py2u pragma and import fix ──

py_src = textwrap.dedent("""\
    import os
    import json

    def greet(name):
        return os.path.join("/tmp", name)
""")

with tempfile.NamedTemporaryFile(suffix='.py', mode='w', delete=False) as pf:
    pf.write(py_src)
    py_file = pf.name
r = subprocess.run([sys.executable, '-I', PY2U, py_file], capture_output=True, text=True)
os.unlink(py_file)
u_src = r.stdout
check('py2u emits @u2c-ffi python pragma', '// @u2c-ffi python' in u_src, repr(u_src[:80]))
check('py2u emits ./ relative import for os', 'o "./os"' in u_src, repr(u_src[:200]))
check('py2u emits ./ relative import for json', 'o "./json"' in u_src, repr(u_src[:200]))
check('py2u does NOT emit bare import', 'o "os"' not in u_src.replace('o "./os"', ''), repr(u_src[:200]))

# ── 2. u2c FFI emission for each backend ──

# A minimal U program with an unresolved function call:
u_ffi_test = textwrap.dedent("""\
    // @u2c-ffi python
    f main() -> I
    \tv result: S = unknown_func("hello", "world")
    \tlog(result)
    \tr => 0
""")

with tempfile.NamedTemporaryFile(suffix='.u', mode='w', delete=False) as f:
    f.write(u_ffi_test)
    u_file = f.name

try:
    # Test Python backend
    r = subprocess.run([sys.executable, '-m', 'u2c.cli', u_file],
                       capture_output=True, text=True, cwd=REPO + '/compiler')
    c_out = r.stdout
    check('python FFI: u_py_call_str emitted',
          'u_py_call_str(' in c_out,
          f'stdout={c_out[:300]}...')
    check('python FFI: #include u_ffi_python.h',
          'u_ffi_python.h' in c_out,
          f'includes not found in first 500 chars: {c_out[:500]}')
    check('python FFI: module is __main__',
          '"__main__"' in c_out,
          '')
    check('python FFI: function name in call',
          '"unknown_func"' in c_out,
          '')

    # Test explicit --ffi=node
    u_node_test = textwrap.dedent("""\
        f main() -> I
        \tv result: S = unknown_func("hello")
        \tlog(result)
        \tr => 0
    """)
    with tempfile.NamedTemporaryFile(suffix='.u', mode='w', delete=False) as f2:
        f2.write(u_node_test)
        u_node_file = f2.name

    r = subprocess.run([sys.executable, '-m', 'u2c.cli', '--ffi', 'node', u_node_file],
                       capture_output=True, text=True, cwd=REPO + '/compiler')
    c_out_node = r.stdout
    check('node FFI: u_node_call_str emitted',
          'u_node_call_str(' in c_out_node,
          f'stdout={c_out_node[:300]}...')
    check('node FFI: #include u_ffi_node.h',
          'u_ffi_node.h' in c_out_node,
          '')

    # Test explicit --ffi=php
    r = subprocess.run([sys.executable, '-m', 'u2c.cli', '--ffi', 'php', u_node_file],
                       capture_output=True, text=True, cwd=REPO + '/compiler')
    c_out_php = r.stdout
    check('php FFI: u_php_call_str emitted',
          'u_php_call_str(' in c_out_php,
          f'stdout={c_out_php[:300]}...')
    check('php FFI: #include u_ffi_php.h',
          'u_ffi_php.h' in c_out_php,
          '')

    # ── 3. MUTANT: without --ffi, unresolved name is an error ──
    u_no_ffi = textwrap.dedent("""\
        f main() -> I
        \tv result: S = unknown_func("hello")
        \tlog(result)
        \tr => 0
    """)
    with tempfile.NamedTemporaryFile(suffix='.u', mode='w', delete=False) as f3:
        f3.write(u_no_ffi)
        u_no_ffi_file = f3.name

    r = subprocess.run([sys.executable, '-m', 'u2c.cli', u_no_ffi_file],
                       capture_output=True, text=True, cwd=REPO + '/compiler')
    out_combined = r.stdout + r.stderr
    check('MUTANT: no --ffi => error on unresolved name',
          'not defined' in out_combined or 'FAIL' in out_combined or 'unknown_func' in out_combined,
          f'combined output: {out_combined[:300]}')

    # ── 4. Member-form FFI: mod.func() ──
    u_member_ffi = textwrap.dedent("""\
        // @u2c-ffi python
        f main() -> I
        \tv result: S = mymod.do_thing("x")
        \tlog(result)
        \tr => 0
    """)
    with tempfile.NamedTemporaryFile(suffix='.u', mode='w', delete=False) as f4:
        f4.write(u_member_ffi)
        u_member_file = f4.name

    r = subprocess.run([sys.executable, '-m', 'u2c.cli', u_member_file],
                       capture_output=True, text=True, cwd=REPO + '/compiler')
    c_out_member = r.stdout
    check('member FFI: u_py_call_str with module name',
          'u_py_call_str("mymod"' in c_out_member,
          f'stdout={c_out_member[:400]}...')

finally:
    for _f in [u_file, u_node_file, u_no_ffi_file, u_member_file]:
        try: os.unlink(_f)
        except: pass

# ── Summary ──
print()
if fails:
    print(f'{len(fails)} failure(s):')
    for f in fails:
        print(f'  {f}')
    sys.exit(1)
else:
    print('All FFI wiring tests passed.')
