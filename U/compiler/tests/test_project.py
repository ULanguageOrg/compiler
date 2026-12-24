"""Multi-file projects: directory imports, cross-module resolution, strict
diagnostics, and file attribution (2026-10-05).

Fixture: tests/fixtures/project_geo -- main.u imports the directory ./lib
(lib/geo.u declares Point and origin(); lib/shapes.u imports ./geo and
declares Box and perimeter()). Run as a script:

    python3 tests/test_project.py
"""
import os, re, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
COMPILER = os.path.dirname(HERE)
FIX = os.path.join(HERE, 'fixtures', 'project_geo')
sys.path.insert(0, COMPILER)

PASS = FAIL = 0


def check(cond, label, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'  PASS  {label}')
    else:
        FAIL += 1
        print(f'  FAIL  {label}' + (f' -- {detail}' if detail else ''))


def build(proj, *flags):
    exe = os.path.join(proj, 'a.out')
    if os.path.exists(exe):
        os.remove(exe)
    r = subprocess.run([sys.executable, '-m', 'u2c', 'build', *flags, os.path.join(proj, 'main.u'), '-o', exe],
                       cwd=COMPILER, capture_output=True, text=True)
    out = r.stdout + r.stderr
    return out, (exe if os.path.exists(exe) else None)


# (label, original text in lib/shapes.u, replacement)
INJECT = [
    ('undefined name',          'r => 4 * bx.side',     'r => 4 * bx.sidee + origen().xx'),
    ('wrong arity',             'r => t.side * t.side', 'r => t.side * t.corner.manhattan()'),
    ('no such method',          'r => t.side * t.side', 'r => t.side * t.corner.volume()'),
    ('argument type mismatch',  'r => t.side * t.side', 'r => t.side * t.corner.manhattan("far")'),
    ('undefined field type',    'corner: Point +M',     'corner: Pointt +M'),
    ('immutable reassignment',  'r => 4 * bx.side',     'kk = 4\n\tkk = 5\n\tr => kk * bx.side'),
    ('missing return path',     'r => 4 * bx.side',     'bx.side > 0 ? r => 4 * bx.side'),
    ('return type mismatch',    'r => t.side * t.side', 'r => "big"'),
]


def main():
    from u2c.codegen.generator import resolve_project
    from u2c.linter import lint_project_files

    tmp = tempfile.mkdtemp(prefix='u_project_')
    proj = os.path.join(tmp, 'p')
    shutil.copytree(FIX, proj)
    try:
        print('[1] directory import resolves to every file in the directory')
        files, errs = resolve_project(os.path.join(proj, 'main.u'))
        rel = sorted(os.path.relpath(f, proj) for f in files)
        check(not errs and rel == ['lib/geo.u', 'lib/shapes.u', 'main.u'], 'o "./lib" -> lib/geo.u, lib/shapes.u', f'{rel} {errs}')
        order = [os.path.relpath(f, proj) for f in files]
        check(order.index('lib/geo.u') < order.index('lib/shapes.u') < order.index('main.u'),
              'dependency order: geo before shapes before main', str(order))

        print('[2] cross-module types resolve in the merged lint with no filters')
        _, errors, _, _ = lint_project_files(files, os.path.join(proj, 'main.u'))
        check(errors == [], 'clean project: 0 raw lint errors', '; '.join(errors[:3]))

        print('[3] the clean project builds and computes the right answer')
        out, exe = build(proj)
        check(exe is not None, 'builds', out[-300:])
        if exe:
            check(subprocess.run([exe]).returncode == 0, 'runs and returns 0 (9 + 12 + 9 + 2 checked in main)')

        print('[4] genuine errors in a non-entry module are errors, attributed to that file')
        shapes = os.path.join(proj, 'lib', 'shapes.u')
        base = open(shapes).read()
        for label, old, new in INJECT:
            assert old in base, label
            open(shapes, 'w').write(base.replace(old, new, 1))
            out, exe = build(proj)
            fails = [l for l in out.splitlines() if '  FAIL ' in l]
            check(fails and exe is None, f'{label}: rejected', out[-200:])
            # The first error is the cause and must name the file; later ones
            # may be cascades at their own sites (an undefined field type
            # also fails main.u's Box(...) construction, untagged, correctly).
            check(fails and '[lib/shapes.u]' in fails[0], f'{label}: names lib/shapes.u', fails[:1])
        # the old behaviour, still available on request
        open(shapes, 'w').write(base.replace(INJECT[3][1], INJECT[3][2], 1))
        out, exe = build(proj, '--lenient-project')
        check(exe is not None and '  WARN ' in out and '  FAIL ' not in out,
              '--lenient-project downgrades it to a warning (pre-2026-10-05 behaviour)')
        open(shapes, 'w').write(base)

        print('[5] a file beats a same-named directory; a missing import is still an error')
        open(os.path.join(proj, 'lib.u'), 'w').write('f lib_marker() -> I\n\tr => 1\n')
        files, errs = resolve_project(os.path.join(proj, 'main.u'))
        rel = sorted(os.path.relpath(f, proj) for f in files)
        check('lib.u' in rel and 'lib/geo.u' not in rel, 'o "./lib" picks lib.u over lib/', str(rel))
        os.remove(os.path.join(proj, 'lib.u'))
        main_u = os.path.join(proj, 'main.u')
        m = open(main_u).read()
        open(main_u, 'w').write(m.replace('o "./lib"', 'o "./nolib"'))
        files, errs = resolve_project(main_u)
        check(any("cannot resolve import './nolib'" in e for e in errs), 'unknown path import reported', str(errs))
        open(main_u, 'w').write(m)
        open(shapes, 'w').write(base.replace('o "./geo"\n', ''))
        out, exe = build(proj)
        check(exe is None and "'Point' is defined in another file but not imported" in out,
              'shapes.u without o "./geo": siblings are not visible implicitly')
        open(shapes, 'w').write(base)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f'\n{PASS}/{PASS + FAIL} tests passed')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
