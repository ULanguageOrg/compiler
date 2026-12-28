"""Actual Lambda alternatives and complete ModType source through strict native U.

This is a bounded typed AST/value-class subset, not the complete native parser.
Peer deep copy is explicitly rejected; no missing implementation is substituted.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_ast_text_parts import main as run_cases
module=ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
NAMES={'Node','Lambda','ListDestructure','Identifier','Block','ModType'}
BASE='from dataclasses import dataclass,field\nfrom typing import List,Optional\nfrom copy import deepcopy as py_model_deepcopy\n'+'\n'.join(ast.unparse(n) for n in module.body if isinstance(n,ast.ClassDef) and n.name in NAMES)+'\n'
SCORE='''def amount(value: str | tuple[str,ModType] | ListDestructure) -> int:
    if isinstance(value,str):
        return len(value)
    if isinstance(value,tuple):
        name,typ=value
        return len(name)+len(typ.base)
    names=value.names
    if names is None:
        return 0
    return len(names)
def total(event: Lambda) -> int:
    result=0
    for value in event.params:
        result+=amount(value)
    return result
'''
CASES={
'Python hash reserves minus one sentinel':'''@dataclass
class Sentinel:
    value: int=0
    def __repr__(self) -> str:
        return 'sentinel'
    def __eq__(self,other: object) -> bool:
        return isinstance(other,Sentinel) and self.value==other.value
    def __hash__(self) -> int:
        return -1
def run() -> int:
    value=Sentinel()
    return 42 if hash(value)==-2 else 0
''',
'nullable scalar lifts keep two and three arm schemas separate':'''def text(value: str | Node | None) -> int:
    if value is None:
        return 0
    if isinstance(value,str):
        return len(value)
    return value.line
def parameter(value: str | tuple[str,ModType] | ListDestructure | None) -> int:
    if value is None:
        return 0
    return amount(value)
def run() -> int:
    value: str | None='ab'
    return text(value)+parameter(value)+38
''',
'all production lambda parameter alternatives':'''def run() -> int:
    typ=ModType('I')
    pattern=ListDestructure(names=['x','y'])
    params: list[str | tuple[str,ModType] | ListDestructure]=['a',('named',typ),pattern]
    event=Lambda(params=params)
    return total(event)+33
''',
'index replacement append and existing list aliases':'''def identity(values: list[str | tuple[str,ModType] | ListDestructure]) -> list[str | tuple[str,ModType] | ListDestructure]:
    return values
def run() -> int:
    typ=ModType('I')
    pair: tuple[str,ModType]=('abc',typ)
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    alias=identity(params)
    alias.append('é😀')
    alias.append(pair)
    pattern=ListDestructure(names=['a','b'])
    alias.append(pattern)
    alias[0]='a'
    return total(Lambda(params=params))+35
''',
'tuple extraction retains peer object alias':'''def run() -> int:
    typ=ModType('I')
    value: str | tuple[str,ModType] | ListDestructure=('x',typ)
    if isinstance(value,tuple):
        name,other=value
        other.base='U32'
        return 42 if typ.base=='U32' and name=='x' else 0
    return 0
''',
'fixed tuple argument return wraps into sum':'''def make(typ: ModType) -> tuple[str,ModType]:
    return ('é😀',typ)
def take(value: str | tuple[str,ModType] | ListDestructure) -> str | tuple[str,ModType] | ListDestructure:
    return value
def run() -> int:
    typ=ModType('I')
    pair=make(typ)
    value=take(pair)
    return amount(value)+39
''',
'empty scalar tuple fields and optional destructure names':'''def run() -> int:
    typ=ModType()
    pattern=ListDestructure()
    empty=ListDestructure(names=[])
    aa=amount('')
    bb=amount(('',typ))
    cc=amount(pattern)
    dd=amount(empty)
    return 42 if aa+bb+cc+dd==0 else 0
''',
'sum predicate receiver executes once':'''def take(state: Node) -> str | tuple[str,ModType] | ListDestructure:
    state.line=state.line+1
    typ=ModType('I')
    return ('x',typ)
def run() -> int:
    state=Node(line=41)
    if isinstance(take(state),tuple):
        return state.line
    return 0
''',
'tuple tag transitions to scalar and object':'''def run() -> int:
    typ=ModType('I')
    value: str | tuple[str,ModType] | ListDestructure=('x',typ)
    aa=amount(value)
    value='ab'
    bb=amount(value)
    value=ListDestructure(names=['a'])
    return aa+bb+amount(value)+37
''',
'fresh lambda params and ModType modifiers factories':'''def run() -> int:
    first=Lambda()
    second=Lambda()
    first.params.append('x')
    aa=ModType('U')
    bb=ModType('U')
    aa.mods.append('+R')
    return 42 if len(second.params)==0 and len(bb.mods)==0 and aa.base=='U32' else 0
''',
'actual ModType equality ignores modifier order and duplicates':'''def run() -> int:
    aa=ModType('I',['+R','+M','+R'])
    bb=ModType('I',['+M','+R'])
    cc=ModType('I',['+N'])
    return 42 if aa==bb and aa!=cc and not aa.__eq__(None) and not aa.__eq__(42) else 0
''',
'actual ModType static parse repr and hash':'''def run() -> int:
    aa=ModType.parse('U+R+M+R')
    bb=ModType('U32',['+M','+R'])
    return 42 if repr(aa)=='U32+M+R' and str(aa)==repr(bb) and hash(aa)==hash(bb) else 0
''',
'actual ModType policy filtering retains original':'''def run() -> int:
    aa=ModType('I',['+R','+M','+R(Events)','+M(MVCC)'])
    bb=aa.without('+R')
    policy=aa.policy_of('+M')
    return 42 if aa.has('+R') and not bb.has('+R') and policy=='MVCC' and len(aa.mods)==4 else 0
''',
'nonmatching equality argument effects execute once':'''def tick(state: Node) -> int:
    state.line=state.line+1
    return 7
def run() -> int:
    value=ModType('I')
    state=Node()
    result=value.__eq__(tick(state))
    return 42 if not result and state.line==1 else 0
''',
'same class equality argument retains alias effects':'''def take(value: ModType) -> ModType:
    value.base='R'
    return value
def run() -> int:
    value=ModType('I')
    result=value.__eq__(take(value))
    return 42 if result and value.base=='R' else 0
''',
'nonmatching primitive and model equality arguments':'''def run() -> int:
    value=ModType('I')
    node=Identifier()
    return 42 if not value.__eq__('I') and not value.__eq__(True) and not value.__eq__(1.5) and not value.__eq__(node) else 0
''',
'Unicode modifier canonical hash matches deduplicated order':'''def run() -> int:
    aa=ModType('é😀',['+R','Ω','+M','Ω'])
    bb=ModType('é😀',['Ω','+M','+R'])
    return 42 if aa==bb and hash(aa)==hash(bb) and repr(aa)==repr(bb) else 0
''',
}
REJECT={
'peer f-string cannot use the U fallback string representation':"def run() -> int:\n    typ=ModType('I')\n    return 42 if f'{typ}'=='I' else 0\n",
'tuple returning call needs ordered arguments':"def label() -> str:\n    return 'x'\ndef peer() -> ModType:\n    return ModType()\ndef pair(aa: str,bb: ModType) -> tuple[str,ModType]:\n    return (aa,bb)\ndef run() -> int:\n    value: str | tuple[str,ModType] | ListDestructure=pair(label(),peer())\n    return 42\n",
'static decorator shadowing cannot change class calls':"def staticmethod(value):\n    return value\ndef run() -> int:\n    return 42\n",
'primitive type name shadowing needs scoped resolution':"def run(bool: int) -> int:\n    return 42\n",
'imported primitive alias cannot masquerade as builtin':"from typing import List as bool\ndef run() -> int:\n    return 42\n",
'wrong node subtype is not a destructure':"def run() -> int:\n    values: list[str | tuple[str,ModType] | ListDestructure]=[Identifier()]\n    event=Lambda(params=values)\n    return 42\n",
'integer is not a parameter alternative':"def run() -> int:\n    event=Lambda(params=[42])\n    return 42\n",
'null is not a parameter alternative':"def run() -> int:\n    event=Lambda(params=[None])\n    return 42\n",
'tuple label must be text':"def run() -> int:\n    typ=ModType()\n    event=Lambda(params=[(42,typ)])\n    return 42\n",
'tuple peer cannot be null':"def run() -> int:\n    event=Lambda(params=[('x',None)])\n    return 42\n",
'tuple peer cannot be a node':"def run() -> int:\n    event=Lambda(params=[('x',Identifier())])\n    return 42\n",
'tuple arity must be fixed':"def run() -> int:\n    typ=ModType()\n    event=Lambda(params=[('x',typ,42)])\n    return 42\n",
'unproven parameter payload':"def run(value: str | tuple[str,ModType] | ListDestructure) -> int:\n    return value.line\n",
'partial scalar proof does not prove tuple':"def run(value: str | tuple[str,ModType] | ListDestructure) -> int:\n    if not isinstance(value,str):\n        return len(value[0])\n    return 0\n",
'wrong mutable list storage':"def run() -> int:\n    values: list[str]=['x']\n    event=Lambda(params=values)\n    return 42\n",
'tuple sum identity is not preserved':"def run(value: str | tuple[str,ModType] | ListDestructure) -> int:\n    if isinstance(value,tuple):\n        return 42 if value is value else 0\n    return 0\n",
'peer copying needs a verified independent memo':"def run() -> int:\n    event=py_model_deepcopy(Lambda())\n    return 42\n",
'peer class cannot escape through alias':"Alias=ModType\ndef run() -> int:\n    return 42\n",
'peer class cannot escape through return':"def run():\n    return ModType\n",
'unknown object equality argument needs resolved storage':"def run(value: object) -> int:\n    typ=ModType()\n    return 42 if typ.__eq__(value) else 0\n",
'equality operands need evaluation order':"def run() -> int:\n    return 42 if ModType('I')==ModType('I') else 0\n",
'reflected comparison needs separate dispatch proof':"def run() -> int:\n    typ=ModType('I')\n    return 42 if 42==typ else 0\n",
'private sum payload is inaccessible':"def run(event: Lambda) -> int:\n    value=event.params[0]\n    return len(value.py_sum_name)\n",
'class name shadowing is rejected':"def run(ModType: int) -> int:\n    return 42\n",
'representation helper cannot be forged':"def py_peer_project_1(value: int) -> int:\n    return 42\ndef run() -> int:\n    return 42\n",
'native equality alias cannot be called by source':"def run() -> int:\n    typ=ModType()\n    return 42 if typ.__equals__(None) else 0\n",
}

if __name__=='__main__':sys.exit(run_cases(base=BASE,score=SCORE,cases=CASES,reject=REJECT))
