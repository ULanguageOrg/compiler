"""Closed dataclass lifecycle and nullable AST predicates, Python/native differential."""
import argparse
import ast
import json
import os
import pathlib
import subprocess
import sys
import tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT, convert, run_native, transpile

BASE = '''from dataclasses import dataclass, field
from copy import deepcopy as py_model_deepcopy
@dataclass
class Base:
    value: int = 0
    events: list[int] = field(default_factory=list)
    left: "Base | None" = None
    def __post_init__(self) -> None:
        self.events.append(self.value)
        self.value = self.value + 1
@dataclass
class Child(Base):
    extra: int = 0
'''
CASES = {
'inherited hook sees complete construction': BASE + '''def run() -> int:
    item = Child(40, extra=2)
    return item.value + item.extra + len(item.events) - 2
''',
'override calls base in order exactly once': BASE + '''@dataclass
class Override(Child):
    def __post_init__(self) -> None:
        self.value = self.value + self.extra
        Child.__post_init__(self)
        self.events.append(self.value)
def run() -> int:
    item = Override(19, extra=1)
    return item.events[0] + item.events[1] + len(item.events) - 1
''',
'override replaces base hook': BASE + '''@dataclass
class Override(Child):
    def __post_init__(self) -> None:
        self.value = self.value + self.extra
def run() -> int:
    item = Override(40, extra=2)
    return item.value + len(item.events)
''',
'factory per instance and explicit shared input': BASE + '''def run() -> int:
    first = Child(20)
    second = Child(20)
    shared: list[int] = []
    third = Child(0, shared)
    fourth = Child(0, shared)
    return first.value + second.value if len(first.events) == 1 and len(second.events) == 1 and len(shared) == 2 else 0
''',
'copy bypasses hook and preserves stored mutation': BASE + '''def run() -> int:
    original = Child(40)
    original.value = 42
    original.left = original
    copied = py_model_deepcopy(original)
    link = copied.left
    if link is None:
        return 0
    if id(link) == id(copied) and id(copied) != id(original) and len(copied.events) == 1:
        copied.events.append(2)
        return copied.value if len(original.events) == 1 else 0
    return 0
''',
'nullable family predicates and subtype tags': BASE + '''def score(item: Base | None) -> int:
    if isinstance(item, Child):
        return 20
    if isinstance(item, Base):
        return 2
    return 0
def run() -> int:
    return score(None) + score(Child()) + score(Base()) + score(Child())
''',
'nullable zero is a real stored value': BASE + '''@dataclass
class OptionalValue(Base):
    limit: int | None = None
    def __post_init__(self) -> None:
        limit = self.limit
        if limit is not None:
            self.value = limit + 42
def run() -> int:
    item = OptionalValue(limit=0)
    return item.value
''',
}
module = ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
actual = 'from dataclasses import dataclass, field\n' + '\n'.join(
    ast.unparse(n) for n in module.body if isinstance(n, ast.ClassDef)
    and n.name in {'Node', 'Block', 'Identifier', 'Member'}) + '\n'
CASES['production nullable child predicates'] = actual + '''def run() -> int:
    empty = Member()
    node = Member(obj=Identifier(name='answer'))
    missing = empty.obj
    child = node.obj
    if isinstance(missing, Identifier):
        return 0
    if isinstance(child, Identifier):
        return 42
    return 0
'''
CASES['super hook uses defining class across inherited method'] = BASE + '''@dataclass
class Middle(Child):
    def __post_init__(self) -> None:
        super().__post_init__()
        self.value = self.value + self.extra
@dataclass
class Leaf(Middle):
    extra: int = 2
def run() -> int:
    item = Leaf(39)
    return item.value if len(item.events) == 1 else 0
'''
CASES['three-level super hook order'] = BASE + '''@dataclass
class Middle(Child):
    def __post_init__(self) -> None:
        super().__post_init__()
        self.events.append(2)
@dataclass
class Leaf(Middle):
    def __post_init__(self) -> None:
        super().__post_init__()
        self.events.append(3)
def run() -> int:
    item = Leaf(36)
    return item.events[0] + item.events[1] + item.events[2] + len(item.events) - 2
'''
CASES['type tuple evaluates subject once'] = BASE + '''def take(item: Base) -> Base:
    item.value = item.value + 1
    return item
def run() -> int:
    item = Child(40)
    if isinstance(take(item), (Child, Base, Child)) and not isinstance(None, (Child, Base)):
        return item.value
    return 0
'''
CASES['required field wrapper and overridden defaults'] = '''from dataclasses import dataclass, field
@dataclass
class Base:
    value: int = field()
    extra: int = field(default=0)
@dataclass
class Child(Base):
    extra: int = field(default=2)
    def __post_init__(self) -> None:
        self.value = self.value + self.extra
def run() -> int:
    return Child(40).value
'''
REJECT = {
    'nullable member arithmetic has no proven local': BASE + '''@dataclass
class Bad(Base):
    limit: int | None = None
    def __post_init__(self) -> None:
        if self.limit is not None:
            self.value = self.limit + 42
def run() -> int:
    return Bad(limit=0).value
''',
    'hook with initvar-like argument': BASE.replace('__post_init__(self)', '__post_init__(self, required: int)'),
    'forged generated hook method': BASE + '''def run() -> int:
    item = Child()
    item.py_model_post_Base()
    return 0
''',
    'explicit super calling convention': BASE.replace('        self.events.append(self.value)', '        super(Base, self).__post_init__()'),
    'decorated hook': BASE.replace('    def __post_init__', '    @staticmethod\n    def __post_init__'),
    'unresolved superclass call': BASE.replace('        self.events.append(self.value)', '        super().__post_init__()'),
    'dynamic hook invocation': BASE + '''def run() -> int:
    item = Child()
    item.__post_init__()
    return 0
''',
    'missing explicit base hook': BASE.replace('        self.events.append(self.value)', '        Child.__post_init__(self)').replace('def __post_init__', 'def initialize'),
}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=pathlib.Path)
    parser.add_argument('--sanitize', action='store_true')
    args = parser.parse_args()
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    results = []
    for number, (label, source) in enumerate(CASES.items()):
        try:
            ns = {}; exec(source, ns)
            expected = ns['run'](); assert expected == 42, expected
            u = convert(source, label, strict=True, advanced=True, closed_model=True)
            if args.output:
                (args.output/f'case-{number}.py').write_text(source)
                (args.output/f'case-{number}.u').write_text(u)
            if args.sanitize:
                c, errors, _ = transpile(u, run_optimizations=False)
                assert not errors, errors
                with tempfile.TemporaryDirectory() as tmp:
                    tmp = pathlib.Path(tmp)
                    (tmp/'generated.c').write_text(c)
                    (tmp/'harness.c').write_text('#include "generated.c"\nint main(void){printf("%d\\n",u_run());return 0;}\n')
                    subprocess.run(['gcc', '-std=gnu11', '-Werror=int-conversion', '-Werror=incompatible-pointer-types', '-O0', '-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-fno-omit-frame-pointer', '-no-pie', '-I', str(ROOT/'u2c/runtime'), str(tmp/'harness.c'), '-lm', '-o', str(tmp/'test')], capture_output=True, check=True, timeout=60)
                    run = subprocess.run([str(tmp/'test')], capture_output=True, text=True, check=True, timeout=10, env={**os.environ, 'ASAN_OPTIONS':'detect_leaks=0', 'UBSAN_OPTIONS':'halt_on_error=1'})
                    assert int(run.stdout) == expected, run.stdout
                    if args.output:
                        (args.output/f'case-{number}.c').write_text(c)
                print('PASS', label, 'ASan/UBSan', flush=True)
            else:
                run_native(label, u, expected)
            results.append({'case':label, 'status':'PASS', 'sanitize':args.sanitize})
        except Exception as exc:
            results.append({'case':label, 'status':'FAIL', 'detail':repr(exc), 'stderr':str(getattr(exc,'stderr',''))[-2500:]})
            print('FAIL', results[-1], flush=True)
    for label, source in REJECT.items():
        try:
            translated = convert(source, label, strict=True, advanced=True, closed_model=True)
            if label == "nullable member arithmetic has no proven local":
                from u2c.linter import lint
                errors, *_ = lint(translated)
                if any("nullable scalar arithmetic" in error for error in errors):
                    raise ValueError("\n".join(errors))
        except ValueError as exc:
            results.append({'case':label, 'status':'EXPECTED_REJECTION', 'detail':str(exc)})
            print('PASS rejects', label, flush=True)
        else:
            results.append({'case':label, 'status':'FAIL', 'detail':'unexpected acceptance'})
            print('FAIL accepts', label, flush=True)
    if args.output:
        (args.output/'summary.json').write_text(json.dumps(results, indent=2)+'\n')
    return int(any(r['status']=='FAIL' for r in results))

if __name__ == '__main__':
    sys.exit(main())
