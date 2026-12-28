"""
tests/test_optimize.py — regression suite for codegen/optimize.py'ss
pass architecture: the pluggable pass registry, the inlining pass, and
the notes/warnings escalation system.

Separate from test_linter.py because these passes only run as part of
the full transpile() pipeline (lint -> optimize -> codegen), not as
part of lint() alone — a test that only calls lint() would silently
not exercise this layer at all, which is exactly the kind of gap that
let real bugs hide earlier in this project. See test_codegen.py'ss
"optimization: named function call inlined" case for the compile-and-
run half of the inlining pass'ss coverage; this file covers the
notes/warnings escalation behavior specifically, and the registry
itself.
"""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from u2c.linter import lint
from u2c.codegen import optimize


CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


@case("registry: both passes are registered")
def _t1():
    names = optimize.registered_pass_names()
    assert 'notes_mixed_mvcc_policy' in names, names
    assert 'inline_small_calls' in names, names


@case("mixed MVCC policy: consistent usage produces no note")
def _t2():
    src = """
	d Config
		port: I +M

	f caller1() -> none
		cfg1: Config +R +M(MVCC) = Config({ port: 80 })

	f caller2() -> none
		cfg2: Config +R +M = Config({ port: 81 })
	"""
    errors, warnings, ast, linter = lint(src.strip())
    assert not errors, errors
    optimize.run_all(linter, ast)
    assert linter.notes == [], linter.notes
    assert linter.warnings == [], linter.warnings


@case("mixed MVCC policy: genuine conflict produces a note AND escalates to warning")
def _t3():
    src = """
	d Config
		port: I +M

	f caller1() -> none
		cfg1: Config +R +M(MVCC) = Config({ port: 80 })

	f caller2() -> none
		cfg2: Config +R -M = Config({ port: 81 })
	"""
    errors, warnings, ast, linter = lint(src.strip())
    assert not errors, errors
    optimize.run_all(linter, ast)
    assert len(linter.notes) == 1, linter.notes
    assert "Config" in linter.notes[0]
    # the note must ALSO have escalated into warnings — an implicit,
    # surprising cost, not just a silent FYI
    escalated = [w for w in linter.warnings if 'Config' in w and 'implicit' in w]
    assert len(escalated) == 1, linter.warnings


@case("inlining: single-expression function is marked for inlining")
def _t4():
    src = """
	f square(val: I) -> I
		r => val * val

	f caller(xx: I) -> I
		r => square(xx)
	"""
    errors, warnings, ast, linter = lint(src.strip())
    assert not errors, errors
    optimize.run_all(linter, ast)
    assert len(linter.inline_targets) == 1, linter.inline_targets


@case("inlining: multi-statement function is NOT marked (out of scope for this pass)")
def _t5():
    src = """
	f noisy(val: I) -> I
		doubled: I +M = val * 2
		r => doubled + 1

	f caller(xx: I) -> I
		r => noisy(xx)
	"""
    errors, warnings, ast, linter = lint(src.strip())
    assert not errors, errors
    optimize.run_all(linter, ast)
    assert len(linter.inline_targets) == 0, linter.inline_targets


@case("inlining: overloaded function name is NOT marked (ambiguous, out of scope)")
def _t6():
    src = """
	f show(val: I) -> I
		r => val

	f show(val: R) -> R
		r => val

	f caller(xx: I) -> I
		r => show(xx)
	"""
    errors, warnings, ast, linter = lint(src.strip())
    assert not errors, errors
    optimize.run_all(linter, ast)
    assert len(linter.inline_targets) == 0, linter.inline_targets


def run():
    print("=== u2c.codegen.optimize regression suite ===\n")
    passed = failed = 0
    for name, fn in CASES:
        try:
            fn()
            print(f"  PASS  {name}")
            passed += 1
        except AssertionError as e:
            print(f"  FAIL  {name}")
            print(f"          {e}")
            failed += 1
    print(f"\n{passed}/{passed + failed} passed")
    return failed == 0


if __name__ == '__main__':
    ok = run()
    sys.exit(0 if ok else 1)
