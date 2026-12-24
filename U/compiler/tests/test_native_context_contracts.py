"""Negative contracts for native lexical cleanup and contextlib lowering."""
import json
import pathlib
import runpy
import sys

ROOT=pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'compiler'))
from u2c.codegen.generator import transpile
from u2c.linter import lint
convert=runpy.run_path(str(ROOT/'tools/py2u.py'))['convert_file']
link=runpy.run_path(str(ROOT/'tools/py2u.py'))['convert_modules']

PREFIX='''from contextlib import contextmanager
class Manager:
    def __init__(self):
        self.value: int=0
    @contextmanager
    def scope(self):
        self.value=self.value+1
        try:
            yield self
        finally:
            self.value=self.value-1
'''
valid=PREFIX+'''def run() -> int:
    manager=Manager()
    with manager.scope() as active:
        active.value=active.value+41
    return manager.value+1
'''
u=convert(valid,strict=True,closed_model=True)
assert not lint(u)[0]
assert not transpile(u)[1]

invalid_python=[
    '''from contextlib import contextmanager
amount=1
class State:
    def __init__(self):
        self.value: int=0
def run() -> int:
    amount=42
    @contextmanager
    def scope(state: State):
        try:
            yield state
        finally:
            state.value=amount
    state=State()
    with scope(state):
        state.value=2
    return state.value
''',
    '''from contextlib import contextmanager
@contextmanager
async def scope(value: int):
    try:
        yield value
    finally:
        pass
''',
    '''from contextlib import contextmanager
@contextmanager
def scope(values: list[int]=[]):
    values.append(1)
    try:
        yield values
    finally:
        values.append(2)
''',
    '''from contextlib import contextmanager
def seed() -> int:
    print('seed')
    return 42
@contextmanager
def scope(value: int=seed()):
    try:
        yield value
    finally:
        pass
''',
    PREFIX.replace('yield self','yield self\n            self.value=9'),
    PREFIX.replace('yield self','yield self\n            yield self'),
    PREFIX.replace('yield self','yield from []'),
    PREFIX.replace('yield self','yield None'),
    PREFIX.replace('self.value=self.value+1','local=42'),
    PREFIX.replace('self.value=self.value-1','return'),
    PREFIX.replace('finally:', 'except Exception:'),
    PREFIX.replace('def scope(self):','def scope(self, argument):'),
    PREFIX.replace('def scope(self):','def scope(self, receiver: int):'),
    PREFIX+'alias=contextmanager\n',
    PREFIX+'def read(contextmanager: int) -> int:\n    return contextmanager\n',
    PREFIX+'def read() -> int:\n    manager=Manager()\n    return manager.py_context_enter()\n',
    PREFIX+'def read() -> int:\n    manager=Manager()\n    return manager.py_context_used\n',
    PREFIX+'def read() -> int:\n    manager=Manager()\n    return manager.py_context_capture_self.value\n',
    PREFIX+'def read() -> int:\n    manager=Manager()\n    return getattr(manager.scope(), "py_context_capture_self").value\n',
    PREFIX+'class PyNativeContext_Forged:\n    pass\n',
    PREFIX+'async def run() -> int:\n    manager=Manager()\n    with manager.scope():\n        return 42\n',
    PREFIX+'def run() -> int:\n    manager=Manager()\n    with manager.scope():\n        yield 42\n',
    PREFIX+'def run() -> int:\n    manager=Manager()\n    with manager.scope() as (aa,bb):\n        return 42\n',
    PREFIX+'def run() -> int:\n    manager=Manager()\n    active=Manager()\n    with manager.scope() as active:\n        active.value=42\n    return active.value\n',
    'from contextlib import suppress\ndef run() -> int:\n    return 42\n',
    'def run() -> int:\n    with 42:\n        return 42\n',
    PREFIX+'def run() -> int:\n    manager=Manager()\n    with manager.scope() as Manager:\n        return Manager().value\n    return 0\n',
    PREFIX+'def answer() -> int:\n    return 42\ndef run() -> int:\n    manager=Manager()\n    with manager.scope() as answer:\n        return answer()\n    return 0\n',
    PREFIX+'''def run() -> int:
    manager=Manager()
    value=1
    try:
        value=42
    finally:
        manager.value=value
    return manager.value
''',
    PREFIX+'''def run() -> int:
    manager=Manager()
    value=1
    try:
        manager.value=42
    finally:
        value=42
    return value
''',
    'def run() -> int:\n    try:\n        return 1\n    finally:\n        return 42\n',
]
for source in invalid_python:
    try:
        result=convert(source,strict=True,closed_model=True)
        _,errors,_=transpile(result)
        assert errors,source
    except (ValueError,TypeError):pass

try:
    link({'main':valid,'contextlib':'def contextmanager(value):\n    return value\n'},'main',strict=True,closed_model=True)
except ValueError:pass
else:raise AssertionError('supplied contextlib implementation was replaced by an intrinsic')

try:
    link({'main':'from aa import answer\nfrom bb import other as answer\n',
          'aa':'def answer() -> int:\n    return 42\n','bb':'def other() -> int:\n    return 1\n'},'main',strict=True,closed_model=True)
except ValueError:pass
else:raise AssertionError('conflicting from-import binding accepted')

U_MANAGER='''d Manager
    f py_context_enter() -> I
        r => 42
    f py_context_exit() -> none
        r => none
'''.replace('    ','\t')
valid_u=U_MANAGER+'f run() -> I\n\tmanager: Manager +M=Manager()\n\tmanager.py_scope((value: I) => (r => value))\n\tr => 0\n'
assert not lint(valid_u)[0]
invalid_u=[
    'manager.py_scope()',
    'manager.py_scope(42)',
    'manager.py_scope(() => (none), 1)',
    'manager.py_scope((aa: I, bb: I) => (none))',
    'manager.py_scope((value: S) => (none))',
    'manager.py_scope(value => (none))',
    'result=manager.py_scope(() => (none))',
    'r => manager.py_scope(() => (none))',
    'manager.py_scope(() => (e 42))',
    'callback=() => (manager.py_scope(() => (none)))',
]
for statement in invalid_u:
    source=U_MANAGER+'f run() -> I\n\tmanager: Manager +M=Manager()\n\t'+statement+'\n\tr => 0\n'
    assert lint(source)[0],source
for manager in [U_MANAGER.replace('f py_context_exit() -> none','f missing_exit() -> none'),
                U_MANAGER.replace('f py_context_exit() -> none','f py_context_exit(extra: I) -> none'),
                U_MANAGER.replace('f py_context_enter() -> I','f py_context_enter(extra: I) -> I')]:
    assert lint(manager+'f run()\n\tmanager=Manager()\n\tmanager.py_scope(() => (none))\n')[0]
for expression in ['none.py_text_repeat(1)','(42).py_text_repeat(1)','"x".py_text_repeat(true)',
                   '"x".py_text_repeat()','"x".py_text_repeat(1,2)']:
    assert lint('f run()\n\t'+expression+'\n')[0],expression
print(json.dumps({'valid_python_contracts':1,'invalid_python_contracts':len(invalid_python),
                  'valid_U_contracts':1,'invalid_U_contracts':len(invalid_u)+3+5,'link_rejections':2}))
