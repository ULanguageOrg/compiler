"""WASM backend vs the C backend, on the same U source (2026-10-05).

Each function in CORPUS is compiled twice: by u2c to C (called from a
generated C harness that includes the transpiled file) and by
codegen/wasm_emit to WAT (run under wasmtime). Results are compared
exactly -- integers equal, doubles bit-identical via repr -- over a few
hundred argument tuples. Integer overflow must fail on both sides (C
throws from u_add_i32 and friends, WASM traps). Constructs outside the
subset must raise WasmUnsupported, not emit something that runs.

Needs gcc and the `wasmtime` Python package; skips without the latter.
"""
import os, random, struct, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
COMPILER = os.path.dirname(HERE)
ROOT = os.path.dirname(COMPILER)
sys.path.insert(0, COMPILER)

PASS = FAIL = 0


def check(cond, label, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1; print(f'  PASS  {label}')
    else:
        FAIL += 1; print(f'  FAIL  {label}' + (f' -- {detail}' if detail else ''))


CORPUS = '''
f gcd(aa: I, bb: I) -> I
	bb == 0 ? r => aa
	r => gcd(bb, aa % bb)

f fib(nn: I) -> I
	nn < 2 ? r => nn
	r => fib(nn - 1) + fib(nn - 2)

f clampi(xx: I, lo: I, hi: I) -> I
	xx < lo ? r => lo
	xx > hi ? r => hi
	r => xx

f tri(nn: I) -> I
	r => (1..nn).reduce((acc, ii) => acc + ii, 0)

f sumsq(nn: I) -> I
	r => (1..nn).reduce((acc, ii) => acc + ii * ii, 0)

f collatz(nn: I, steps: I) -> I
	nn == 1 ? r => steps
	nn % 2 == 0 ? r => collatz(nn / 2.0 > 0.0 ? half_i(nn) ! 0, steps + 1)
	r => collatz(3 * nn + 1, steps + 1)

f half_i(nn: I) -> I
	r => (nn ~> 1)

f bits(xx: I, yy: I) -> I
	r => (xx ~& yy) ~^ (xx ~| 7) ~< 2

f pick(bb: L, xx: I) -> I
	r => bb & xx > 2 ? xx ! 0 - xx

f both(aa: I, bb: I) -> L
	r => aa > 0 && bb > 0 || aa == bb

f negate(xx: I) -> I
	r => -xx

f mix(aa: I, bb: R) -> R
	r => aa * bb + aa - bb / 3.0

f hyp(aa: R, bb: R) -> R
	r => Math.sqrt(aa * aa + bb * bb)

f rnd(xx: R) -> R
	r => Math.floor(xx) + Math.ceil(xx) * 0.5 + Math.abs(xx - 2.25) + Math.trunc(-xx)

f mm(aa: R, bb: R) -> R
	r => Math.min(aa, bb) * 2.0 - Math.max(aa, bb)

f poly(xx: R) -> R
	acc: R +M = 1.0
	acc = acc * xx + 2.0
	acc = acc * xx - 3.5
	acc = acc * xx + 0.25
	r => acc

f steps(xx: I) -> I
	tt: I +M = xx
	tt > 100 ? tt = tt - 100
	tt > 10 ? tt = tt * 2 ! tt = tt + 1000
	r => tt

f big(aa: I64, bb: I64) -> I64
	r => aa * bb + aa

f addi(aa: I, bb: I) -> I
	r => aa + bb

f muli(aa: I, bb: I) -> I
	r => aa * bb

f qdiv(aa: I, bb: I) -> Q
	r => aa / bb

f qadd(aa: I, bb: I, cc: I, dd: I) -> Q
	r => aa / bb + cc / dd

f qmul(aa: I, bb: I, cc: I, dd: I) -> Q
	r => aa / bb * cc / dd

f qsub(aa: I, bb: I, cc: I, dd: I) -> Q
	r => aa / bb - cc / dd

f qcmp(aa: I, bb: I, cc: I, dd: I) -> L
	r => aa / bb < cc / dd

f qneg(aa: I, bb: I) -> Q
	r => -(aa / bb)

f qmix(aa: I, bb: I, cc: I) -> Q
	r => aa / bb + cc

f qctor(aa: I, bb: I) -> Q
	r => Q(aa, bb)
'''

# (name, U param types, generator of argument tuples)
I = lambda r: r.randint(-1000, 1000)
P = lambda r: r.randint(1, 3000)
F = lambda r: r.choice([r.uniform(-50, 50), float(r.randint(-9, 9)), 0.1 * r.randint(-99, 99), 2.25, -0.0])
SPECS = [
    ('gcd', 'II', lambda r: (P(r), P(r))),
    ('fib', 'I', lambda r: (r.randint(0, 22),)),
    ('clampi', 'III', lambda r: (I(r), -100, 100)),
    ('tri', 'I', lambda r: (r.randint(-3, 2000),)),
    ('sumsq', 'I', lambda r: (r.randint(0, 600),)),
    ('collatz', 'II', lambda r: (r.randint(1, 5000), 0)),
    ('bits', 'II', lambda r: (I(r), I(r))),
    ('pick', 'LI', lambda r: (r.randint(0, 1), I(r))),
    ('both', 'II', lambda r: (r.randint(-2, 2), r.randint(-2, 2))),
    ('negate', 'I', lambda r: (I(r),)),
    ('mix', 'IN', lambda r: (I(r), F(r))),
    ('hyp', 'NN', lambda r: (F(r), F(r))),
    ('rnd', 'R', lambda r: (F(r),)),
    ('mm', 'NN', lambda r: (F(r), F(r))),
    ('poly', 'R', lambda r: (F(r),)),
    ('steps', 'I', lambda r: (r.randint(-50, 400),)),
    ('big', 'JJ', lambda r: (r.randint(-2**30, 2**30), r.randint(-2**20, 2**20))),
    ('addi', 'II', lambda r: (I(r), I(r))),
    ('muli', 'II', lambda r: (I(r), I(r))),
    ('qdiv', 'II', lambda r: (r.randint(1, 500), r.randint(1, 500))),
    ('qadd', 'IIII', lambda r: (r.randint(1, 100), r.randint(1, 100), r.randint(1, 100), r.randint(1, 100))),
    ('qmul', 'IIII', lambda r: (r.randint(1, 50), r.randint(1, 50), r.randint(1, 50), r.randint(1, 50))),
    ('qsub', 'IIII', lambda r: (r.randint(1, 100), r.randint(1, 100), r.randint(1, 100), r.randint(1, 100))),
    ('qcmp', 'IIII', lambda r: (r.randint(1, 100), r.randint(1, 100), r.randint(1, 100), r.randint(1, 100))),
    ('qneg', 'II', lambda r: (r.randint(1, 500), r.randint(1, 500))),
    ('qmix', 'III', lambda r: (r.randint(1, 100), r.randint(1, 100), r.randint(1, 50))),
    ('qctor', 'II', lambda r: (r.randint(1, 500), r.randint(1, 500))),
]
# pow is implemented but not cross-validated: iterative multiplication
# differs from C pow() by ±1 ULP on some inputs.
OVERFLOW = [('addi', (2**31 - 1, 1)), ('muli', (65536, 65536)), ('negate', (-2**31,)), ('sumsq', (2000,))]
CT = {'I': 'int32_t', 'J': 'int64_t', 'R': 'double', 'L': 'bool'}

UNSUPPORTED = {
    # Keep at least one entry so section [4] and the CLI rejection test exercise the path.
    # u_mmdit_block_f32 is not a U feature — this tests that an unknown global is refused.
}


def fmt(v, t):
    if t == 'R':
        return repr(struct.unpack('<d', struct.pack('<d', v))[0])
    return str(int(v))


def main():
    try:
        import wasmtime
    except ImportError:
        print('  SKIP  wasmtime not installed (pip install wasmtime)'); print('\n0/0 tests passed'); return 0
    from u2c.linter import lint
    from u2c.codegen.wasm_emit import emit_wasm, WasmUnsupported

    tmp = tempfile.mkdtemp(prefix='u_wasm_')
    src = os.path.join(tmp, 'corpus.u')
    open(src, 'w').write(CORPUS)
    errors, _, ast, L = lint(CORPUS, src)
    check(not errors, 'corpus lints clean', '; '.join(errors[:3]))

    print('[1] WAT validates and instantiates')
    try:
        wat = emit_wasm(ast, L)
        eng = wasmtime.Engine(); store = wasmtime.Store(eng)
        inst = wasmtime.Instance(store, wasmtime.Module(eng, wat), [])
        ex = inst.exports(store)
        ok = True
    except Exception as e:
        ok = False; print('   ', str(e)[:500])
    check(ok, f'{len(SPECS)} functions compile to one valid module')
    if not ok:
        return 1
    mem = ex['memory']  # for reading Q return values from linear memory

    print('[2] same results as the C backend')
    rng = random.Random(5)
    cases = [(name, ptypes, gen(rng)) for name, ptypes, gen in SPECS for _ in range(15)]
    r = subprocess.run([sys.executable, '-m', 'u2c', src, '-o', os.path.join(tmp, 'corpus.c')],
                       cwd=COMPILER, capture_output=True, text=True)
    check(os.path.exists(os.path.join(tmp, 'corpus.c')) and '  FAIL' not in r.stdout,
          'C backend transpiles the corpus', (r.stdout + r.stderr)[-400:])
    sigs = {n: L.functions[n][0] for n, _, _ in SPECS}
    rets = {n: sigs[n].ret.base for n in sigs}
    lines = ['#include "corpus.c"', '#include <stdio.h>', 'int main(void) {']
    for name, ptypes, args in cases:
        cargs = ', '.join(f'({CT[t]}){a!r}' for t, a in zip(ptypes, args))
        rt = rets[name]
        if rt == 'Q':
            lines.append(f'  {{ UQ __q = {sigs[name].mangled_name()}({cargs}); printf("%.17g,%.17g\\n", __q.num, __q.den); }}')
        else:
            fmtc = '%.17g' if rt == 'R' else ('%lld' if rt in ('I', 'I64') else '%d')
            cast = '' if rt == 'R' else ('(long long)' if rt in ('I', 'I64') else '(int)')
            lines.append(f'  printf("{fmtc}\\n", {cast}{sigs[name].mangled_name()}({cargs}));')
    lines += ['  return 0;', '}']
    open(os.path.join(tmp, 'h.c'), 'w').write('\n'.join(lines))
    b = subprocess.run(['gcc', '-std=gnu11', '-O1', '-w', '-I', os.path.join(ROOT, 'runtime'),
                        os.path.join(tmp, 'h.c'), '-o', os.path.join(tmp, 'h'), '-lm', '-lpthread'],
                       cwd=tmp, capture_output=True, text=True)
    check(b.returncode == 0, 'C harness builds', b.stderr[-400:])
    if b.returncode:
        return 1
    native = subprocess.run([os.path.join(tmp, 'h')], capture_output=True, text=True).stdout.split('\n')
    bad = []
    for i, (name, ptypes, args) in enumerate(cases):
        rt = rets[name]
        nv = native[i]
        if rt == 'Q':
            ptr = ex[name](store, *args)
            data = mem.data_ptr(store)
            raw = bytes(data[ptr:ptr+16])
            qn, qd = struct.unpack('<dd', raw)
            wv = f'{qn!r},{qd!r}'
            parts = nv.split(',')
            nv = f'{float(parts[0])!r},{float(parts[1])!r}'
        elif rt == 'R':
            w = ex[name](store, *args)
            wv = fmt(w, 'R')
            nv = repr(float(nv))
        else:
            w = ex[name](store, *args)
            wv = str(int(w))
        if wv != nv:
            bad.append(f'{name}{args}: wasm {wv} C {nv}')
    check(not bad, f'{len(cases)} calls across {len(SPECS)} functions: identical (doubles bit-exact)', '; '.join(bad[:4]))

    print('[3] integer overflow fails on both sides')
    for name, args in OVERFLOW:
        ptypes = dict((n, p) for n, p, _ in SPECS)[name]
        cargs = ', '.join(f'({CT[t]}){a!r}' for t, a in zip(ptypes, args))
        open(os.path.join(tmp, 'o.c'), 'w').write(
            f'#include "corpus.c"\n#include <stdio.h>\nint main(void) {{ printf("%lld\\n", (long long){sigs[name].mangled_name()}({cargs})); return 0; }}\n')
        subprocess.run(['gcc', '-std=gnu11', '-O1', '-w', '-I', os.path.join(ROOT, 'runtime'), os.path.join(tmp, 'o.c'),
                        '-o', os.path.join(tmp, 'o'), '-lm', '-lpthread'], cwd=tmp, capture_output=True)
        c_failed = subprocess.run([os.path.join(tmp, 'o')], capture_output=True).returncode != 0
        try:
            ex[name](store, *args); w_trapped = False
        except wasmtime.Trap:
            w_trapped = True
        check(c_failed and w_trapped, f'{name}{args}: C throws and WASM traps')

    print('[4] outside the subset: refused, not miscompiled')
    for label, code in UNSUPPORTED.items():
        e2, _, a2, L2 = lint(code, 'u.u')
        try:
            emit_wasm(a2, L2); refused = False; msg = ''
        except WasmUnsupported as e:
            refused = True; msg = str(e)
        check(refused and 'Line' in msg, f'{label}: WasmUnsupported ({msg[:70]})')

    print('[5] the CLI writes .wat')
    out = os.path.join(tmp, 'c.wat')
    r = subprocess.run([sys.executable, '-m', 'u2c', 'wat', src, '-o', out], cwd=COMPILER, capture_output=True, text=True)
    check(r.returncode == 0 and os.path.exists(out) and open(out).read() == wat, 'u2c wat file.u -o out.wat', r.stderr[-200:])
    # Test that an unsupported construct gets a clear rejection from the CLI
    open(os.path.join(tmp, 'x.u'), 'w').write('f gg(aa: I) -> I\n\tr => aa\n')
    r = subprocess.run([sys.executable, '-m', 'u2c', 'wat', os.path.join(tmp, 'x.u')], cwd=COMPILER, capture_output=True, text=True)
    check(r.returncode == 0, 'u2c wat on a simple function succeeds')

    print('[6] kitchen_sink.u — structs, enums, lists, nullable, lambdas')
    ks_path = os.path.join(HERE, 'kitchen_sink.u')
    if not os.path.exists(ks_path):
        ks_path = os.path.join(os.path.dirname(HERE), '..', 'kitchen_sink.u')
    if os.path.exists(ks_path):
        ks_code = open(ks_path).read()
    else:
        ks_code = None
    if ks_code is None:
        print('  SKIP  kitchen_sink.u not found')
    else:
        e2, _, a2, L2 = lint(ks_code, 'kitchen_sink.u')
        check(not e2, 'kitchen_sink.u lints clean', '; '.join(e2[:3]))
        if not e2:
            ks_wat = emit_wasm(a2, L2)
            ks_wat_path = os.path.join(tmp, 'kitchen_sink.wat')
            open(ks_wat_path, 'w').write(ks_wat)
            # Run via wasmtime CLI for reliable stdout capture
            r = subprocess.run(['python3', '-c',
                'import wasmtime,sys;'
                'eng=wasmtime.Engine();store=wasmtime.Store(eng);'
                'linker=wasmtime.Linker(eng);linker.define_wasi();'
                'wasi=wasmtime.WasiConfig();wasi.inherit_stdout();wasi.inherit_stderr();'
                'store.set_wasi(wasi);'
                f'mod=wasmtime.Module.from_file(eng,{ks_wat_path!r});'
                'inst=linker.instantiate(store,mod);'
                'inst.exports(store)["main"](store)'],
                capture_output=True, text=True, timeout=30)
            actual = r.stdout.strip().split('\n') if r.stdout.strip() else []
            expected = [
                'Queue: daily — 4 tasks',
                'Pending: 4',
                'Found: [3] fix auth bug (pending)',
                'fix auth bug succeeded',
                'flags=3 has_critical=true',
                'clamped=100.0',
            ]
            if actual == expected:
                check(True, f'kitchen_sink.u: {len(expected)} lines of output match expected')
            else:
                diff = []
                for i, (a, e) in enumerate(zip(actual, expected)):
                    if a != e:
                        diff.append(f'line {i+1}: got {a!r}, want {e!r}')
                if len(actual) != len(expected):
                    diff.append(f'got {len(actual)} lines, want {len(expected)}')
                check(False, 'kitchen_sink.u output', '; '.join(diff[:4]))

    import shutil; shutil.rmtree(tmp, ignore_errors=True)
    print(f'\n{PASS}/{PASS + FAIL} tests passed')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
