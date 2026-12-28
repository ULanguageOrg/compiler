"""Regression tests for bounded linking and typed heterogeneous tuples."""
import ast, pathlib, sys, runpy
from test_py2u_transforms import run_native, check, link, convert
ROOT=pathlib.Path(__file__).resolve().parents[2]
CASES={
'fixed tuple return/index':'''def pair() -> tuple[int,str]:
    return (40,'ab')
def run() -> int:
    thing = pair()
    return thing[0] + len(thing[-1])
''',
'fixed tuple destructure':'''def read(thing: tuple[int,str]) -> int:
    num, text = thing
    return num + len(text)
def run() -> int:
    return read((40,'ab'))
''',
'list of tuples':'''def run() -> int:
    pairs: list[tuple[int,str]] = [(10,'ab'),(27,'abc')]
    total = 0
    for num, text in pairs:
        total += num + len(text)
    return total
''',
'list of tuple fields':'''class Sig:
    pairs: list[tuple[int,str]]
    def __init__(self, pairs: list[tuple[int,str]]):
        self.pairs = pairs
    def count(self) -> int:
        total = 0
        for num, text in self.pairs:
            total += num + len(text)
        return total
def run() -> int:
    item = Sig(pairs=[(40,'ab')])
    return item.count()
''',
'list of tuple append':'''def run() -> int:
    pairs: list[tuple[int,str]] = []
    pairs.append((40,'ab'))
    return pairs[0][0] + len(pairs[0][1])
''',
'object tuple field':'''class Item:
    def __init__(self, value: int):
        self.value = value
def get() -> tuple[str,Item]:
    return ('ab',Item(40))
def run() -> int:
    text, obj = get()
    return len(text)+obj.value
''',
'Unicode whitespace':'''def run() -> int:
    text = '\u2003\u3000é😀\t\n'
    return 42 if text.strip()=='é😀' and text.lstrip()=='é😀\t\n' and text.rstrip()=='\u2003\u3000é😀' else 0
''',
'all whitespace':'''def run() -> int:
    text = '\u2003\u3000\t\n'
    return 42 if text.strip()=='' and text.lstrip()=='' and text.rstrip()=='' else 0
''',
'reserved C names':'''def run() -> int:
    close = 40
    close += 2
    return close
''',
'comprehension makes fresh list':'''def run() -> int:
    vals = [40,2]
    fresh = [val for val in vals]
    fresh[0] = 0
    return vals[0] + vals[1]
''',
}
# Actual Python fixtures contain escaped tab/newline, not literal line breaks.
for name in ('Unicode whitespace','all whitespace'):
    CASES[name]=CASES[name].replace('\t\n','\\t\\n')
failed=0
for name,source in CASES.items():
    try:check(name,source)
    except Exception as e:failed+=1;print('FAIL',name,repr(e),getattr(e,'stderr',b'')[-1800:],flush=True)
for name,source in {
 'dynamic tuple index': 'def run(index: int) -> int:\n    data: tuple[int,str] = (1,"s")\n    return data[index]\n',
 'tuple compare': 'def run() -> bool:\n    aa: tuple[int,str] = (1,"s")\n    bb: tuple[int,str] = (1,"s")\n    return aa==bb\n',
}.items():
    try:convert(source,name,strict=True,advanced=True)
    except ValueError:print('PASS rejects',name,flush=True)
    else:failed+=1;print('FAIL accepts',name,flush=True)
# Fold actual ordered set/map initialization; verify lexical scopes rather than
# alias names alone. Evaluate trusted test fixtures in native builds.
for name,sources,expected in [
 ('deterministic table',{'dep': 'BASE = {"b","a"}\nALL = BASE | {"c"}\nTABLE = {tag: tag for tag in sorted(ALL)}\ndef get_value() -> str:\n    return TABLE["b"]\n','main':'from dep import get_value\ndef run() -> int:\n    return 42 if get_value()=="b" else 0\n'},42),
 ('comprehension scope',{'dep':'item = 99\ndef total() -> int:\n    vals = [item for item in range(1,4)]\n    return vals[0]+vals[1]+vals[2]\n','main':'from dep import total\ndef run() -> int:\n    return total()\n'},6),
]:
    try:
        u,manifest=link(sources,'main');assert manifest['order']==['dep','main'];run_native(name,u,expected)
    except Exception as e:failed+=1;print('FAIL',name,repr(e),getattr(e,'stderr',b'')[-1800:],flush=True)
for name,sources in {
 'arbitrary initializer':{'main':'BAD = open("/dev/null")\n'},
 'unordered map initializer':{'main':'KEYS = {"b","a"}\nBAD = {key:key for key in KEYS}\n'},
 'mutable alias':{'main':'A = [1,2]\nB = A\n'},
 'late import':{'main':'A=1\nfrom dep import answer\n','dep':'answer=42\n'},
}.items():
    try:link(sources,'main')
    except ValueError:print('PASS rejects',name,flush=True)
    else:failed+=1;print('FAIL accepts',name,flush=True)
# Test the mechanically synthesized dataclass constructor with explicit scope:
# general decorator/equality semantics are still flagged for review.
source='''from dataclasses import dataclass,field
@dataclass
class Config:
    name: str = 'bad'
    vals: list[int] = field(default_factory=list)
    def __post_init__(self):
        if self.name=='bad':
            self.name='ok'
def run() -> int:
    first=Config()
    second=Config()
    first.vals.append(42)
    return 42 if first.name=='ok' and second.name=='ok' and len(second.vals)==0 else 0
'''
try:
    ns={};exec(source,ns);run_native('dataclass lifecycle subset',convert(source,'lifecycle',strict=False,advanced=True),ns['run']())
except Exception as e:failed+=1;print('FAIL dataclass lifecycle subset',repr(e),getattr(e,'stderr',b'')[-1800:],flush=True)
source='''from dataclasses import dataclass, field
@dataclass
class Base:
    value: int = 1
    vals: list[int] = field(default_factory=list)
    def __post_init__(self):
        self.value += 1
@dataclass
class Middle(Base):
    value: int = 20
    extra: int = 2
@dataclass
class Child(Middle):
    extra: int = 3
def run() -> int:
    first = Child()
    second = Child(17, extra=4)
    first.vals.append(99)
    return first.value + second.value + first.extra if len(second.vals) == 0 and second.extra == 4 else 0
'''
try:
    ns={};exec(source,ns)
    run_native('inherited dataclass defaults/order/post-init',convert(source,'inherited_lifecycle',strict=False,advanced=True),ns['run']())
    try:convert(source,'inherited_lifecycle',strict=True,advanced=True)
    except ValueError as exc:assert 'class decorators/inheritance' in str(exc)
    else:raise AssertionError('constructor support bypassed the strict dataclass review')
except Exception as e:failed+=1;print('FAIL inherited dataclass lifecycle',repr(e),getattr(e,'stderr',b'')[-1800:],flush=True)

# Collection defaults must retain their declared ABI and be fresh per instance.
source = "from dataclasses import dataclass, field\n@dataclass\nclass Base:\n    nums: list[int] = field(default_factory=list)\n    kv: dict[str, int] = field(default_factory=dict)\n    seen: set[int] = field(default_factory=set)\n@dataclass\nclass Child(Base):\n    value: int = 42\ndef run() -> int:\n    first = Child()\n    second = Child()\n    first.nums.append(1)\n    first.kv['key'] = 2\n    first.seen.add(3)\n    return second.value if len(second.nums) == 0 and len(second.kv) == 0 and len(second.seen) == 0 else 0\n"
try:
    ns={};exec(source,ns)
    run_native('inherited fresh list/map/set factories',convert(source,'factories',strict=False,advanced=True),ns['run']())
except Exception as e:failed+=1;print('FAIL inherited collection factories',repr(e),getattr(e,'stderr',b'')[-1800:],flush=True)
try:convert('def run() -> str:\n    return chr(65)\n','chr',strict=True,advanced=True)
except ValueError as exc:assert 'chr requires' in str(exc)
else:failed+=1;print('FAIL strict accepted unverified chr',flush=True)
try:convert('def run() -> bool:\n    vals: set[int] = set()\n    return vals.add(1) is None\n','set_add_result',strict=True,advanced=True)
except ValueError as exc:assert 'set.add result' in str(exc)
else:failed+=1;print('FAIL strict accepted set.add as a value',flush=True)

sys.exit(bool(failed))
