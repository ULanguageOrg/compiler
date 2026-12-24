"""Native differential tests for experimental bootstrap value representations."""
import ast, pathlib, sys, runpy
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import run_native, convert, ROOT
BASE='''from dataclasses import dataclass
@dataclass
class Base:
    value: int = 0
    def amount(self) -> int:
        return self.value
@dataclass
class Child(Base):
    extra: int = 0
    def amount(self) -> int:
        return self.value + self.extra
@dataclass
class Other(Base):
    def amount(self) -> int:
        return self.value * 2
'''
GRAPH='''from dataclasses import dataclass
from typing import Optional
from copy import deepcopy as py_model_deepcopy
@dataclass
class Base:
    value: int = 0
    left: Optional['Base'] = None
    right: Optional['Base'] = None
@dataclass
class Child(Base):
    extra: int = 0
'''
EXC='''def leaf(value: int) -> int:
    if value < 0:
        raise ValueError('bad number')
    if value == 0:
        raise TypeError('empty')
    return value + 1
def middle(value: int) -> int:
    answer = leaf(value)
    return answer * 2
def relay(value: int) -> int:
    return middle(value)
def runone(value: int) -> int:
    try:
        return relay(value)
    except ValueError as exc:
        return len(str(exc))
    except TypeError as exc:
        return len(str(exc)) + 1
'''
actual=ast.parse((ROOT/'u2c/ast_nodes.py').read_text()); selected=[n for n in actual.body if isinstance(n,ast.ClassDef) and n.name in ('Node','Identifier')]; AST='from dataclasses import dataclass,field\n'+ '\n'.join(ast.unparse(n) for n in selected)+'\n'
# Exact real expression declarations, with only explicit audited annotations
# on node-valued edges for this projection (not a claim about all AST fields).
expr_names={'Node','Identifier','Member','BinOp','Assignment'}
expr_nodes=[n for n in actual.body if isinstance(n,ast.ClassDef) and n.name in expr_names]
for node in expr_nodes:
    for field in node.body:
        if isinstance(field,ast.AnnAssign) and field.target.id in ('obj','left','right','lhs','rhs'):
            # This historical projection tests only node-valued edges.
            # The full reference fields now explicitly also admit lists;
            # those are covered by the lossless graph audit, not this subset.
            assert ast.unparse(field.annotation) in ('Any', 'Node | list | None', 'Node | None')
            field.annotation=ast.parse("Optional['Node']",mode='eval').body
EXPR_AST='from dataclasses import dataclass,field\nfrom typing import Optional\nfrom copy import deepcopy as py_model_deepcopy\n'+'\n'.join(ast.unparse(n) for n in expr_nodes)+'\n'
CASES=[
('runtime dispatch',BASE+'''def choose(flag: bool) -> Base:
    if flag:
        return Child(20,2)
    return Other(10)
def run() -> int:
    aa = choose(True)
    bb = choose(False)
    if isinstance(aa, Child) and isinstance(bb, Base):
        return aa.amount()+bb.amount()
    return 0
''',{'closed_model':True}),
('cyclic copy',GRAPH+'''def run() -> int:
    item = Child(40)
    item.left = item
    item.right = item
    result = py_model_deepcopy(item)
    part = result.left
    other = result.right
    if part is not None:
        if other is not None:
            if id(part) == id(result) and id(other) == id(part) and id(result) != id(item):
                return result.value + 2
    return 0
''',{'closed_model':True}),
('shared child clone',GRAPH+'''def run() -> int:
    item = Base(1)
    child = Child(40, extra=2)
    item.left = child
    item.right = child
    result = py_model_deepcopy(item)
    part = result.left
    other = result.right
    if part is not None:
        if other is not None:
            if id(part) == id(other) and id(part) != id(child) and isinstance(part, Child):
                part.value = 41
                return other.value + child.value
    return 0
''',{'closed_model':True}),
('actual AST Node and Identifier',AST+'''def make() -> Node:
    return Identifier(line=40, col=2, name='test')
def run() -> int:
    node = make()
    if isinstance(node, Identifier):
        return node.line + node.col
    return 0
''',{'closed_model':True}),
('actual compound assignment AST clone',EXPR_AST+'''def run() -> int:
    leaf = Identifier(line=40, name='x')
    expr = Member(obj=leaf, attr='n')
    copied = py_model_deepcopy(expr)
    stmt = Assignment(lhs=expr, rhs=BinOp(op='+', left=copied, right=leaf))
    rhs: Optional[Node] = stmt.rhs
    if rhs is not None:
        if isinstance(rhs, BinOp):
            lhs_copy: Optional[Node] = rhs.left
            if lhs_copy is not None:
                if isinstance(lhs_copy, Member):
                    child: Optional[Node] = lhs_copy.obj
                    if child is not None:
                        if id(child) != id(leaf) and id(lhs_copy) != id(expr):
                            return child.line + 2
    return 0
''',{'closed_model':True}),
('shared scalar collection copy','''from dataclasses import dataclass
from copy import deepcopy as py_model_deepcopy
@dataclass
class Base:
    first: list[int]
    second: list[int]
@dataclass
class Child(Base):
    value: int = 0
def run() -> int:
    data = [40,2]
    item = Child(data, data)
    result = py_model_deepcopy(item)
    part = result.first
    part[0] = 41
    return result.second[0] + item.first[0]
''',{'closed_model':True}),
('distinct equal collection copy','''from dataclasses import dataclass
from copy import deepcopy as py_model_deepcopy
@dataclass
class Base:
    first: list[int]
    second: list[int]
@dataclass
class Child(Base):
    value: int = 0
def run() -> int:
    item = Child([40,2],[40,2])
    result = py_model_deepcopy(item)
    part = result.first
    part[0] = 41
    return result.second[0] + item.first[0]
''',{'closed_model':True}),
('three-level exceptions',EXC+'''def run() -> int:
    return runone(-1) + runone(0) + runone(12)
''',{'checked_exceptions':True}),
('typed scalar/list union','''def choose(value: int | list[int]) -> int:
    if isinstance(value, list):
        return value[0]+value[1]
    return value
def run() -> int:
    return choose([19,20])+choose(3)
''',{}),
('reverse call graph', '\n'.join('def step%d(value):\n    return step%d(value)'%(i,i+1) for i in range(36))+'\ndef step36(value):\n    return value + 1\ndef run() -> int:\n    return step0(41)\n',{}),
('inferred terminal branch','''def choose(flag):
    if flag:
        return 40
    else:
        return 2
def run() -> int:
    return choose(True)+choose(False)
''',{}),
]
REJECT=[('forged tag',BASE+'''def run() -> int:
    aa = Child(1)
    aa.py_model_tag = 2
    return aa.amount()
''',{'closed_model':True}),('nonexhaustive catch',EXC.replace('    except TypeError as exc:\n        return len(str(exc)) + 1\n','')+'\ndef run() -> int:\n    return runone(0)\n',{'checked_exceptions':True}),('unsupported KeyError',EXC.replace('ValueError','KeyError')+'\ndef run() -> int:\n    return runone(-1)\n',{'checked_exceptions':True}),('unsupported nested list copy',GRAPH.replace('    extra: int = 0','    extra: list[list[int]] = None')+'''def run() -> int:
    item = Child(0)
    result = py_model_deepcopy(item)
    return 0
''',{'closed_model':True})]
if __name__=='__main__':
    fail=0
    for name,src,flags in CASES:
        try:
            ns={};exec(src,ns);expected=ns['run']();u=convert(src,name,strict=True,advanced=True,**flags);run_native(name,u,expected)
        except Exception as e:fail+=1;print('FAIL',name,repr(e),getattr(e,'stderr',b'')[-2000:],flush=True)
    for name,src,flags in REJECT:
        try:convert(src,name,strict=True,advanced=True,**flags)
        except ValueError:print('PASS rejects',name,flush=True)
        else:fail+=1;print('FAIL accepts',name,flush=True)
    sys.exit(bool(fail))
