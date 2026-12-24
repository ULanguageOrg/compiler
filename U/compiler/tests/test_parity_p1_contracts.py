"""P1 source regressions: binding, argument order, map keys and strict failure.

The fixed 56-suite / 698-case baseline remains separately measured. These are
additional execution checks, not replacements for existing expectations.
"""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from u2c.codegen.generator import transpile
from u2c.codegen.funcs import FuncCodegen
convert = runpy.run_path(str(ROOT.parent / 'tools/py2u.py'))['convert_file']

RECORD = '''from dataclasses import dataclass
@dataclass
class Record:
    first: int = 10
    second: int = 20
    third: int = 30
def tick(events: list[int], value: int) -> int:
    events.append(value)
    return value
'''
PYTHON_CASES = {
    'constructor keywords retain source effect order': RECORD + '''def run() -> int:
    events: list[int] = []
    obj = Record(first=tick(events,1), third=tick(events,3))
    return events[0]*1000 + events[1]*100 + obj.first*10 + obj.third
''',
    'reversed constructor keywords retain source effect order': RECORD + '''def run() -> int:
    events: list[int] = []
    obj = Record(third=tick(events,3), first=tick(events,1))
    return events[0]*1000 + events[1]*100 + obj.first*10 + obj.third
''',
    'free function keywords retain source effect order': RECORD + '''def combine(first: int=10, second: int=20, third: int=30) -> int:
    return first*10 + third
def run() -> int:
    events: list[int] = []
    result = combine(first=tick(events,1), third=tick(events,3))
    return events[0]*1000 + events[1]*100 + result
''',
    'scalar argument reads follow prior effects': RECORD + '''def run() -> int:
    events: list[int] = []
    obj = Record(first=tick(events,1), third=len(events))
    return obj.first*10 + obj.third
''',
    'short constructor parameter keywords use parameter names': '''class Pair:
    def __init__(self, x: int=20, y: int=22):
        self.left = x
        self.right = y
def run() -> int:
    value = Pair(y=22, x=20)
    return value.left + value.right
''',
    'scalar temporary names avoid user locals': RECORD + '''def run() -> int:
    events: list[int] = []
    _u_call_arg_1 = 40
    obj = Record(first=tick(events,1), third=tick(events,3))
    return _u_call_arg_1 + obj.first + len(events) - 1
''',
    'argument exception stops later arguments before construction': '''from dataclasses import dataclass
@dataclass
class Record:
    first: int = 0
    second: int = 0
def failing(events: list[int], value: int) -> int:
    events.append(value)
    if value == 1:
        raise ValueError('first argument')
    return value
def read(events: list[int]) -> Record | None:
    try:
        return Record(first=failing(events,1), second=failing(events,2))
    except Exception:
        return None
def run() -> int:
    events: list[int] = []
    result = read(events)
    return 42 if result is None and len(events)==1 and events[0]==1 else 0
''',
}
U_CASES = {
    'map zero and negative keys survive initialization and mutation': ('''f run() -> I
    values: {I:I}+M = {0:20,-1:22}
    values[0] = 21
    r => (values[0] x 0) + (values[-1] x 0)
''', 43),
    'literal field keys stay strings when a local shares their spelling': ('''f run() -> I
    field: I = 7
    values: {S:I} = {field:42}
    r => values["field"] x 0
''', 42),
}


def execute(label, source, expected):
    builds = 0
    for optimize in (False, True):
        c, errors, _ = transpile(source, label, run_optimizations=optimize)
        assert not errors, (label, errors)
        assert c is not None
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'generated.c').write_text(c)
            (folder / 'driver.c').write_text('#include "generated.c"\nint main(void) { printf("%d\\n", u_run()); return 0; }\n')
            for mode in ('O0', 'O2', 'sanitized'):
                command = ['gcc', '-std=gnu11', '-Werror=int-conversion',
                           '-Werror=incompatible-pointer-types', '-Werror=implicit-function-declaration',
                           '-O0' if mode == 'O0' else '-O2', '-I', str(ROOT / 'u2c/runtime')]
                if mode == 'sanitized':
                    command += ['-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-fno-omit-frame-pointer', '-no-pie']
                command += [str(folder / 'driver.c'), '-lm', '-o', str(folder / 'program')]
                built = subprocess.run(command, capture_output=True, timeout=60)
                assert built.returncode == 0, (label, mode, built.stderr.decode(errors='replace'))
                env = dict(os.environ)
                env.update(ASAN_OPTIONS='detect_leaks=0', UBSAN_OPTIONS='halt_on_error=1')
                ran = subprocess.run([str(folder / 'program')], capture_output=True, text=True, timeout=10, env=env)
                assert ran.returncode == 0 and ran.stdout == str(expected) + '\n', (label, mode, ran.returncode, ran.stdout, ran.stderr, expected)
                builds += 1
    print('PASS', label, flush=True)
    return builds


def main():
    builds = 0
    for label, source in PYTHON_CASES.items():
        namespace = {}
        exec(source, namespace)
        expected = namespace['run']()
        u = convert(source, label, strict=True, closed_model=True)
        builds += execute(label, u, expected)
    for label, (source, expected) in U_CASES.items():
        builds += execute(label, source.replace('    ', '\t'), expected)
    negatives = ['id([])', 'id({})', 'id(())', 'id("text")', 'id(1)', 'id(1,2)']
    for value in negatives:
        try:
            convert('def run():\n    return ' + value + '\n', 'unproved identity', strict=True, advanced=True)
        except ValueError:
            pass
        else:
            raise AssertionError('unproved identity accepted: ' + value)
    with patch.object(FuncCodegen, 'emit_function', side_effect=ValueError('injected emission failure')):
        try:
            transpile('f run() -> I\n\tr => 42\n')
        except ValueError as error:
            assert str(error) == 'injected emission failure'
        else:
            raise AssertionError('emission failure silently dropped a function body')
    print(json.dumps({'execution_cases':len(PYTHON_CASES)+len(U_CASES), 'native_builds_and_runs':builds,
                      'identity_rejections':len(negatives), 'emission_failure_propagation':1,
                      'ASan_leak_detection':False}))


if __name__ == '__main__':
    main()
