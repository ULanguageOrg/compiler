"""u2c test — run .test.u files in a project.

A test file is any .u file whose name ends with .test.u or lives in a
tests/ directory. Each test file is a standalone program with a main()
that returns 0 on success.

Usage:
    u2c test                    # run all tests in the project
    u2c test tests/math.test.u  # run a specific test
    u2c test --filter pattern   # run tests matching a pattern
    u2c test --watch            # re-run on file changes
    u2c test --lint-only        # just lint, don't compile/run

Test file conventions:
    f main(args: [S]) -> I
        // assertions use guards — nonzero return = failure
        fib(10) != 55 ? r => 1
        fib(0) != 0 ? r => 2
        log("PASS: fibonacci")
        r => 0
"""

import glob
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def find_tests(root, pattern=None):
    """Find all test files in a project."""
    tests = []
    # tests/ directory
    test_dir = os.path.join(root, 'tests')
    if os.path.isdir(test_dir):
        for path in sorted(glob.glob(os.path.join(test_dir, '**', '*.u'), recursive=True)):
            tests.append(path)
    # *.test.u anywhere in src/
    src_dir = os.path.join(root, 'src')
    if os.path.isdir(src_dir):
        for path in sorted(glob.glob(os.path.join(src_dir, '**', '*.test.u'), recursive=True)):
            tests.append(path)
    # *.test.u in root
    for path in sorted(glob.glob(os.path.join(root, '*.test.u'))):
        tests.append(path)
    if pattern:
        tests = [t for t in tests if pattern in t]
    return tests


def run_test(test_path, u2c_path, runtime_dir, cc='cc', lint_only=False, verbose=False):
    """Compile and run a single test. Returns (name, passed, message)."""
    name = os.path.relpath(test_path)

    # Step 1: Compile U → C
    try:
        args = [sys.executable, '-m', 'u2c', test_path]
        if lint_only:
            args.append('--check')
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=30,
            cwd=os.path.dirname(u2c_path) if u2c_path else None
        )
        if result.returncode != 0:
            return name, False, f'compile error:\n{result.stderr or result.stdout}'
        if lint_only:
            return name, True, 'lint OK'
        c_source = result.stdout
    except subprocess.TimeoutExpired:
        return name, False, 'compile timeout (30s)'
    except Exception as exc:
        return name, False, f'compile exception: {exc}'

    # Step 2: Compile C → binary
    with tempfile.NamedTemporaryFile(suffix='.c', mode='w', delete=False) as cf:
        cf.write(c_source)
        c_path = cf.name
    bin_path = c_path.replace('.c', '')

    try:
        cc_args = [cc, '-O0', '-w']
        if runtime_dir:
            cc_args.extend(['-I', runtime_dir])
        cc_args.extend(['-o', bin_path, c_path, '-lm'])
        result = subprocess.run(cc_args, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            return name, False, f'gcc error:\n{result.stderr}'
    except subprocess.TimeoutExpired:
        return name, False, 'gcc timeout (30s)'
    finally:
        os.unlink(c_path)

    # Step 3: Run the binary
    try:
        result = subprocess.run([bin_path], capture_output=True, text=True, timeout=10)
        os.unlink(bin_path)
        if result.returncode == 0:
            output = result.stdout.strip()
            return name, True, output if verbose else ''
        else:
            return name, False, f'exit code {result.returncode}\n{result.stdout}{result.stderr}'
    except subprocess.TimeoutExpired:
        try:
            os.unlink(bin_path)
        except OSError:
            pass
        return name, False, 'runtime timeout (10s)'


def cmd_test(argv):
    """Entry point for `u2c test`."""
    import argparse
    parser = argparse.ArgumentParser(prog='u2c test', description='Run U tests')
    parser.add_argument('files', nargs='*', help='Specific test files (default: all)')
    parser.add_argument('--filter', '-f', default=None, help='Filter tests by pattern')
    parser.add_argument('--lint-only', action='store_true', help='Lint only, skip compile/run')
    parser.add_argument('--verbose', '-v', action='store_true', help='Show test output')
    parser.add_argument('--cc', default=None, help='C compiler (default: cc)')
    parser.add_argument('--watch', '-w', action='store_true', help='Re-run on file changes')
    args = parser.parse_args(argv)

    root = os.getcwd()
    u2c_path = os.path.abspath(__file__)
    runtime_dir = str(Path(__file__).parent / 'runtime')
    cc = args.cc or os.environ.get('CC', 'cc')

    if args.files:
        tests = args.files
    else:
        tests = find_tests(root, args.filter)

    if not tests:
        print('No test files found.')
        print('  Test files: tests/*.u, src/**/*.test.u, *.test.u')
        return 1

    def run_all():
        passed = 0
        failed = 0
        failures = []
        t0 = time.time()

        for test_path in tests:
            name, ok, msg = run_test(
                test_path, u2c_path, runtime_dir,
                cc=cc, lint_only=args.lint_only, verbose=args.verbose
            )
            if ok:
                passed += 1
                print(f'  \033[32m✓\033[0m {name}')
                if msg and args.verbose:
                    for line in msg.split('\n'):
                        print(f'    {line}')
            else:
                failed += 1
                failures.append((name, msg))
                print(f'  \033[31m✗\033[0m {name}')
                if msg:
                    for line in msg.strip().split('\n')[:5]:
                        print(f'    {line}')

        elapsed = time.time() - t0
        print()
        total = passed + failed
        if failed == 0:
            print(f'\033[32m{passed}/{total} passed\033[0m ({elapsed:.1f}s)')
        else:
            print(f'\033[31m{failed} failed\033[0m, {passed} passed ({elapsed:.1f}s)')

        return 0 if failed == 0 else 1

    if not args.watch:
        return run_all()

    # Watch mode
    print(f'Watching {len(tests)} test(s)... (Ctrl+C to stop)\n')
    last_mtimes = {}
    try:
        while True:
            changed = False
            for t in tests:
                try:
                    mt = os.path.getmtime(t)
                except OSError:
                    continue
                if t not in last_mtimes or mt > last_mtimes[t]:
                    last_mtimes[t] = mt
                    changed = True
            if changed:
                print('\033[2J\033[H')  # clear screen
                print(f'[{time.strftime("%H:%M:%S")}] Running tests...\n')
                run_all()
                print()
            time.sleep(1)
    except KeyboardInterrupt:
        print('\nStopped.')
        return 0
