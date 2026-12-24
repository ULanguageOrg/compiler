"""Native Python-vs-U tests for closed-model recursive collection graphs."""
import pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import run_native, convert
PREFIX='from dataclasses import dataclass, field\nfrom copy import deepcopy as py_model_deepcopy\n'
CASES={
'nested shared lists': '''@dataclass
class Base:
    rows: list[list[int]]
    other: list[list[int]]
@dataclass
class Child(Base):
    value: int = 0
def run() -> int:
    shared = [40,2]
    rows: list[list[int]] = []
    rows.append(shared)
    rows.append(shared)
    item = Child(rows,rows)
    result = py_model_deepcopy(item)
    row = result.rows[0]
    row[0] = 41
    return result.other[1][0]+item.rows[0][0]
''',
'object list cycle': '''@dataclass
class Base:
    children: list['Base']
    value: int = 0
@dataclass
class Child(Base):
    extra: int = 0
def run() -> int:
    children: list[Base] = []
    item = Child(children,40,2)
    children.append(item)
    children.append(item)
    result = py_model_deepcopy(item)
    part = result.children[0]
    if id(part) == id(result) and id(result.children[1]) == id(part) and id(result) != id(item):
        return part.value + part.extra
    return 0
''',
'shared string map': '''@dataclass
class Base:
    first: dict[str,int]
    second: dict[str,int]
@dataclass
class Child(Base):
    value: int = 0
def run() -> int:
    values = {'a':40,'b':2}
    item = Child(values,values)
    result = py_model_deepcopy(item)
    part = result.first
    part['a'] = 41
    return result.second['a'] + item.first['a']
''',
'map of shared lists': '''@dataclass
class Base:
    items: dict[str,list[int]]
    values: list[int]
@dataclass
class Child(Base):
    extra: int = 0
def run() -> int:
    shared = [40,2]
    items: dict[str,list[int]] = {}
    items['a'] = shared
    items['b'] = shared
    item = Child(items,shared)
    result = py_model_deepcopy(item)
    part = result.values
    part[0] = 41
    return result.items['a'][0]+result.items['b'][0]+item.values[0]
''',
'fresh collection default': '''@dataclass
class Base:
    items: list[int] = field(default_factory=list)
@dataclass
class Child(Base):
    extra: int = 0
def run() -> int:
    item = Child()
    other = Child()
    item.items.append(42)
    return len(item.items)*42 + len(other.items)
''',
}
if __name__=='__main__':
    fail=0
    for label,source in CASES.items():
        try:
            source=PREFIX+source; ns={};exec(source,ns);expected=ns['run']()
            # closed model requires the copy alias to be used only for model copying
            u=convert(source,label,strict=True,advanced=True,closed_model=True)
            run_native(label,u,expected)
        except Exception as exc:
            print('FAIL',label,repr(exc),(getattr(exc,'stderr',None) or b'')[-2500:],flush=True);fail+=1
    sys.exit(bool(fail))
