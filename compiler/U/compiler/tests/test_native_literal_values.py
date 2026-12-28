"""Exact production Literal.value through strict closed-model native lowering.

Six distinct arms, lossless literal payloads and shared list/node clone memos.
This bounded typed-model audit is not complete parser or compiler coverage.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_ast_text_parts import main as run_cases
module=ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
NAMES={'Node','Literal','Identifier','Block','Member'}
BASE='from dataclasses import dataclass,field\nfrom copy import deepcopy as py_model_deepcopy\n'+'\n'.join(ast.unparse(n) for n in module.body if isinstance(n,ast.ClassDef) and n.name in NAMES)+'\n'
VALUE='str | int | float | bool | list[Node | None] | None'
SCORE=f'''def kind(value: {VALUE}) -> int:
    if value is None:
        return 0
    if isinstance(value,bool):
        return 4
    if isinstance(value,int):
        return 2
    if isinstance(value,float):
        return 3
    if isinstance(value,str):
        return 1
    return 5
'''
CASES={
'six production arms keep bool separate from int':'''def run() -> int:
    first=kind(Literal().value)
    second=kind(Literal(value='').value)
    third=kind(Literal(value=0).value)
    fourth=kind(Literal(value=-0.0).value)
    fifth=kind(Literal(value=False).value)
    sixth=kind(Literal(value=[]).value)
    return 42 if first==0 and second==1 and third==2 and fourth==3 and fifth==4 and sixth==5 else 0
''',
'wide signed integers stay exact decimal values':f'''def text(value: {VALUE}) -> str:
    if isinstance(value,int):
        return str(value)
    return ''
def run() -> int:
    aa=Literal(value=1267650600228229401496703205377)
    bb=Literal(value=-1267650600228229401496703205377)
    return 42 if text(aa.value)=='1267650600228229401496703205377' and text(bb.value)=='-1267650600228229401496703205377' else 0
''',
'embedded NUL and escape sentinel preserve Unicode length and repr':f'''def text(value: {VALUE}) -> int:
    if isinstance(value,str):
        return 42 if len(value)==5 and repr(value)=="'a\\\\x00\\\\x01é😀'" else 0
    return 0
def run() -> int:
    event=Literal(value='a\\x00\\x01é😀')
    return text(event.value)
''',
}
CASES.update({
'bool is an int subtype while repr retains its own arm':f'''def show(value: {VALUE}) -> str:
    if isinstance(value,int):
        return repr(value)
    return ''
def run() -> int:
    yes=Literal(value=True)
    no=Literal(value=False)
    number=Literal(value=1)
    return 42 if show(yes.value)=='True' and show(no.value)=='False' and show(number.value)=='1' else 0
''',
'signed wide integer and boolean numeric comparisons':f'''def bigger(value: {VALUE}) -> bool:
    if isinstance(value,int):
        return value>1267650600228229401496703205376
    return False
def same(value: {VALUE}) -> bool:
    if isinstance(value,int):
        return value==1
    return False
def negative(value: {VALUE}) -> bool:
    if isinstance(value,int):
        return value<-1267650600228229401496703205376
    return False
def run() -> int:
    aa=Literal(value=1267650600228229401496703205377)
    bb=Literal(value=-1267650600228229401496703205377)
    cc=Literal(value=True)
    return 42 if bigger(aa.value) and negative(bb.value) and same(cc.value) else 0
''',
'all falsey arms retain their actual tags':f'''def yes(value: {VALUE}) -> bool:
    return bool(value)
def no(value: {VALUE}) -> bool:
    return not value
def run() -> int:
    aa=Literal()
    bb=Literal(value='')
    cc=Literal(value=0)
    dd=Literal(value=-0.0)
    ee=Literal(value=False)
    ff=Literal(value=[])
    return 42 if no(aa.value) and no(bb.value) and no(cc.value) and no(dd.value) and no(ee.value) and not yes(ff.value) else 0
''',
'truth covers nonempty string integer float bool and list':f'''def yes(value: {VALUE}) -> bool:
    if value:
        return True
    return False
def conditional(value: {VALUE}) -> int:
    return 42 if value else 0
def run() -> int:
    aa=Literal(value='\\x00')
    bb=Literal(value=-1267650600228229401496703205377)
    cc=Literal(value=0.25)
    dd=Literal(value=True)
    ee=Literal(value=[None])
    return conditional(dd.value) if yes(aa.value) and yes(bb.value) and yes(cc.value) and yes(ee.value) else 0
''',
'float guard returns binary64 value without integer coercion':f'''def number(value: {VALUE}) -> float:
    if isinstance(value,float):
        return value
    return 0.0
def run() -> int:
    aa=Literal(value=-0.125)
    bb=Literal(value=0.125)
    return 42 if number(aa.value)==-0.125 and number(bb.value)==0.125 else 0
''',
'encoded string equality compares complete payload':f'''def equal(value: {VALUE}) -> bool:
    if isinstance(value,str):
        return value=='a\\x00b\\x01é😀'
    return False
def run() -> int:
    aa=Literal(value='a\\x00b\\x01é😀')
    bb=Literal(value='a')
    return 42 if equal(aa.value) and not equal(bb.value) else 0
''',
'list extraction retains child and list aliases':f'''def items(value: {VALUE}) -> list[Node | None]:
    if isinstance(value,list):
        return value
    return []
def run() -> int:
    child=Identifier(line=40)
    nodes: list[Node | None]=[child]
    event=Literal(value=nodes)
    alias=items(event.value)
    alias.append(None)
    first=alias[0]
    if first is not None:
        first.line=first.line+2
        return child.line if len(nodes)==2 else 0
    return 0
''',
'field replacement leaves captured literal and list intact':f'''def count(value: {VALUE}) -> int:
    if isinstance(value,list):
        return len(value)
    return 0
def run() -> int:
    nodes: list[Node | None]=[None,None]
    event=Literal(value=nodes)
    snapshot=event.value
    event.value=False
    return 42 if count(snapshot)==2 and kind(event.value)==4 and len(nodes)==2 else 0
''',
'nullable elements clone shared children without original mutation':f'''def inspect(value: {VALUE},original: Node) -> int:
    if isinstance(value,list):
        first=value[0]
        second=value[1]
        absent=value[2]
        if first is not None:
            if second is not None:
                first.line=first.line+1
                return 42 if second.line==21 and original.line==20 and absent is None and id(first)==id(second) and id(first)!=id(original) else 0
    return 0
def run() -> int:
    child=Identifier(line=20)
    nodes: list[Node | None]=[child,child,None]
    event=Literal(value=nodes)
    copied=py_model_deepcopy(event)
    return inspect(copied.value,child)
''',
'clone preserves a list cycle through its Literal node':f'''def inspect(value: {VALUE},copied: Node,original: Node) -> int:
    if isinstance(value,list):
        first=value[0]
        if first is not None:
            return 42 if id(first)==id(copied) and id(first)!=id(original) else 0
    return 0
def run() -> int:
    nodes: list[Node | None]=[]
    event=Literal(value=nodes)
    nodes.append(event)
    copied=py_model_deepcopy(event)
    return inspect(copied.value,copied,event)
''',
'clone shares list memo between Block body and Literal payload':f'''def inspect(value: {VALUE},body: list[Node | None]) -> int:
    if isinstance(value,list):
        return 42 if value is body else 0
    return 0
def run() -> int:
    nodes: list[Node | None]=[]
    event=Literal(value=nodes)
    nodes.append(event)
    original=Block(body=nodes)
    copied=py_model_deepcopy(original)
    first=copied.body[0]
    if first is not None:
        if isinstance(first,Literal):
            value=first.value
            body=copied.body
            return inspect(value,body)
    return 0
''',
'clone retains all immutable payloads including encoded text':f'''def text(value: {VALUE}) -> bool:
    if isinstance(value,str):
        return len(value)==2 and repr(value)=="'\\\\x00😀'"
    return False
def run() -> int:
    aa=Literal(value='\\x00😀')
    bb=py_model_deepcopy(aa)
    return 42 if text(bb.value) and id(aa)!=id(bb) else 0
''',
'predicate call executes exactly once':f'''def take(state: Node) -> {VALUE}:
    state.line=state.line+1
    return True
def run() -> int:
    state=Node(line=41)
    if isinstance(take(state),int):
        return state.line
    return 0
''',
'loop rechecks truth after literal reassignment':f'''def run() -> int:
    value: {VALUE}=True
    total=0
    while value:
        total=42
        value=None
    return total
''',
})
CASES['bounded int bool and normal string parameter boxing executes real values']=f'''def numeric(value: {VALUE}) -> str:
    if isinstance(value,int):
        return str(value)
    return ''
def text(value: {VALUE}) -> bool:
    if isinstance(value,str):
        return len(value)==3 and repr(value)=="'é\\\\x01😀'"
    return False
def probe(number: int,flag: bool,word: str) -> bool:
    aa=Literal(value=number)
    bb=Literal(value=flag)
    cc=Literal(value=word)
    return numeric(aa.value)=='-2147483648' and numeric(bb.value)=='True' and text(cc.value)
def run() -> int:
    return 42 if probe(-2147483648,True,'é\\x01😀') else 0
'''
REJECT={
'wide integer cannot extract into bounded int':f'''def run(value: {VALUE}) -> int:
    if isinstance(value,int):
        return value
    return 0
''',
'raw string extraction requires length aware public string ABI':f'''def text(value: {VALUE}) -> str:
    if isinstance(value,str):
        return value
    return ''
def run() -> int:
    return 42
''',
}
REJECT.update({
'local integer arithmetic needs range proof before boxing':"def run() -> int:\n    value=2147483647+1\n    event=Literal(value=value)\n    return 42\n",
'local integer conversion cannot hide wide source value':"def run() -> int:\n    value=int('1267650600228229401496703205377')\n    event=Literal(value=value)\n    return 42\n",
'direct int conversion rejects unimplemented radix':"def run() -> int:\n    event=Literal(value=int('123',8))\n    return 42\n",
'boolean addition must not become a bool payload':"def run() -> int:\n    event=Literal(value=True+False)\n    return 42\n",
'boolean unary minus must produce int semantics':"def run() -> int:\n    event=Literal(value=-True)\n    return 42\n",
'boolean inversion must produce int semantics':"def run() -> int:\n    event=Literal(value=~True)\n    return 42\n",
'boolean arithmetic local cannot hide wrong payload kind':"def run() -> int:\n    value=True+False\n    event=Literal(value=value)\n    return 42\n",
'null call must not lose its side effects':"def tick(state: Node) -> None:\n    state.line=state.line+1\ndef run() -> int:\n    state=Node(line=41)\n    event=Literal(value=tick(state))\n    return state.line\n",
'future null binding cannot disappear before evaluation':"def run() -> int:\n    event=Literal(value=missing)\n    missing=None\n    return 42\n",
'literal integer arithmetic is not native bounded arithmetic':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,int):\n        result=value+1\n    return 42\n",
'comparison arithmetic needs exact wide lowering':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,int):\n        return 42 if value>2**100 else 0\n    return 0\n",
'unguarded int float comparison':f"def run(value: {VALUE}) -> int:\n    return 42 if value==1.0 else 0\n",
'guarded int float cross comparison':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,int):\n        return 42 if value==1.0 else 0\n    return 0\n",
'wire ordering is not Unicode ordering':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,str):\n        return 42 if value<'a' else 0\n    return 0\n",
'opaque wrapper equality is not Python scalar equality':f"def run(value: {VALUE},other: {VALUE}) -> int:\n    return 42 if value==other else 0\n",
'primitive identity is not wrapper identity':f"def run(value: {VALUE}) -> int:\n    return 42 if value is value else 0\n",
'list equality needs recursive element semantics':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,list):\n        return 42 if value==[] else 0\n    return 0\n",
'float repr needs Python shortest formatting':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,float):\n        text=repr(value)\n    return 42\n",
'list repr needs logical recursive formatting':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,list):\n        text=repr(value)\n    return 42\n",
'raw string str conversion cannot truncate NUL':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,str):\n        text=str(value)\n    return 42\n",
'list payload requires nullable invariant element type':"def run() -> int:\n    children: list[Identifier]=[Identifier()]\n    event=Literal(value=children)\n    return 42\n",
'integer list is not an AST list':"def run() -> int:\n    event=Literal(value=[1])\n    return 42\n",
'bare Node is not a Literal value arm':"def run() -> int:\n    event=Literal(value=Identifier())\n    return 42\n",
'fresh literal list effects require ordered bindings':"def run() -> int:\n    event=Literal(value=[Identifier(),Identifier()])\n    return 42\n",
'escaped scalar is not normal text before boxing':"def run() -> int:\n    text='a\\x00b'\n    event=Literal(value=text)\n    return 42\n",
'unpaired surrogate requires Unicode scalar representation':"def run() -> int:\n    event=Literal(value='\\ud800')\n    return 42\n",
'bit resource bound is explicit':"def run() -> int:\n    event=Literal(value=0x1"+'0'*16384+")\n    return 42\n",
'private payload cannot be forged':f"def run(value: {VALUE}) -> int:\n    return value.py_sum_tag\n",
'unguarded list length requires proof':f"def run(value: {VALUE}) -> int:\n    return len(value)\n",
'chained comparisons need ordered bindings':f"def run(value: {VALUE}) -> int:\n    if isinstance(value,int):\n        return 42 if 0<value<3 else 0\n    return 0\n",
'wide native local cannot silently narrow into Literal':"def run() -> int:\n    number=1267650600228229401496703205377\n    event=Literal(value=number)\n    return 42\n",
})
CASES['direct decimal conversion boxes without a bounded integer temporary']="""def run() -> int:
    event=Literal(value=int('1267650600228229401496703205377'))
    value=event.value
    if isinstance(value,int):
        return 42 if str(value)=='1267650600228229401496703205377' else 0
    return 0
"""
CASES['binary text boxes signed prefixes Unicode digits and underscores']="""def run() -> int:
    event=Literal(value=int('  -0B_١٠١_٠١٠  ',base=2))
    value=event.value
    if isinstance(value,int):
        return 42 if str(value)=='-42' else 0
    return 0
"""
_aliases=''.join('    left_'+str(i)+'=aa\n    right_'+str(i)+'=bb\n    aa=right_'+str(i)+'\n    bb=left_'+str(i)+'\n' for i in range(20))
CASES['shared alias graph reaches each integer definition once']='def run() -> int:\n    aa=42\n    bb=aa\n'+_aliases+"    event=Literal(value=aa)\n    value=event.value\n    if isinstance(value,int):\n        return 42 if str(value)=='42' else 0\n    return 0\n"
REJECT['shared alias graph cannot hide a wide ordinary integer']='def run() -> int:\n    aa=1267650600228229401496703205377\n    bb=aa\n'+_aliases+'    event=Literal(value=aa)\n    return 42\n'
if __name__=='__main__':sys.exit(run_cases(base=BASE,score=SCORE,cases=CASES,reject=REJECT))
