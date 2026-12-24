"""Strict native fixed tuples in unchanged production AST fields.

This is a typed subset and does not claim a full native parser or arbitrary
Python tuple identity/operations. Expected rejections are reported separately.
"""
import argparse,ast,json,os,pathlib,subprocess,sys,tempfile
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT,convert,run_native,transpile
from u2c.linter import lint
module=ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
def declarations(names):
    return 'from dataclasses import dataclass,field\nfrom typing import List,Optional\nfrom copy import deepcopy as py_model_deepcopy\n'+'\n'.join(ast.unparse(n) for n in module.body if isinstance(n,ast.ClassDef) and n.name in names)+'\n'
BASE=declarations({'Node','Identifier','ErrorThrow','Block','Member'})
MAP=declarations({'Node','Identifier','MapLiteral','Block'})
CASES={}
def case(label,body,base=BASE):CASES[label]=base+body
case('production nullable tuple fields clone and traverse','''def run() -> int:
    child=Identifier(line=40)
    pairs: list[tuple[str | None,Node | None]]=[('ab',child),(None,None)]
    event=ErrorThrow(typ='Error',pairs=pairs)
    copied=py_model_deepcopy(event)
    total=0
    for key,value in copied.pairs:
        if key is not None:
            total+=len(key)
        if value is not None:
            total+=value.line
    return total
''')
case('empty and null names remain distinct','''def run() -> int:
    event=ErrorThrow()
    event.pairs.append((None,None))
    event.pairs.append(('',Identifier(line=40)))
    total=0
    for key,value in event.pairs:
        if key is None:
            total+=1
        else:
            total+=len(key)+1
        if value is not None:
            total+=value.line
    return total
''')
case('Unicode names retain code point length','''def run() -> int:
    pairs: list[tuple[str | None,Node | None]]=[('é😀',Identifier(line=40))]
    event=py_model_deepcopy(ErrorThrow(pairs=pairs))
    total=0
    for key,value in event.pairs:
        if key is not None:
            total+=len(key)
        if value is not None:
            total+=value.line
    return total
''')
case('tuple payload points back to cloned root','''def run() -> int:
    event=ErrorThrow(line=40)
    event.pairs.append(('ab',event))
    copied=py_model_deepcopy(event)
    for key,value in copied.pairs:
        if value is not None:
            if id(value)==id(copied) and id(value)!=id(event):
                return value.line+2
    return 0
''')
case('shared child across tuple payloads','''def run() -> int:
    child=Identifier(line=20)
    pairs: list[tuple[str | None,Node | None]]=[('a',child),('b',child)]
    copied=py_model_deepcopy(ErrorThrow(pairs=pairs))
    first=copied.pairs[0]
    second=copied.pairs[1]
    aa=first[1]
    bb=second[-1]
    if aa is None:
        return 0
    if bb is None:
        return 0
    aa.line=aa.line+1
    return aa.line+bb.line if id(aa)==id(bb) and child.line==20 else 0
''')
case('shared pair list remains shared across nodes','''def run() -> int:
    pairs: list[tuple[str | None,Node | None]]=[('a',None)]
    first=ErrorThrow(pairs=pairs)
    second=ErrorThrow(pairs=pairs)
    nodes: list[Node | None]=[first,second]
    copied=py_model_deepcopy(Block(body=nodes))
    aa=copied.body[0]
    bb=copied.body[1]
    if aa is None:
        return 0
    if bb is None:
        return 0
    aa.pairs.append(('new',None))
    return 42 if len(bb.pairs)==2 and len(pairs)==1 else 0
''')
case('distinct equal pair lists stay distinct','''def run() -> int:
    first: list[tuple[str | None,Node | None]]=[('a',None)]
    second: list[tuple[str | None,Node | None]]=[('a',None)]
    nodes: list[Node | None]=[ErrorThrow(pairs=first),ErrorThrow(pairs=second)]
    copied=py_model_deepcopy(Block(body=nodes))
    aa=copied.body[0]
    bb=copied.body[1]
    if aa is None:
        return 0
    if bb is None:
        return 0
    aa.pairs.append(('new',None))
    return 42 if len(bb.pairs)==1 and len(first)==1 else 0
''')
case('fresh production pair defaults','''def run() -> int:
    first=ErrorThrow()
    second=ErrorThrow()
    first.pairs.append(('value',Identifier(line=42)))
    return 42 if len(first.pairs)==1 and len(second.pairs)==0 else 0
''')
case('fixed index tuple parameter and return','''def make(value: Node | None) -> tuple[str | None,Node | None]:
    return ('ab',value)
def amount(pair: tuple[str | None,Node | None]) -> int:
    key,value=pair
    total=0
    if key is not None:
        total+=len(key)
    if value is not None:
        total+=value.line
    return total
def run() -> int:
    return amount(make(Identifier(line=40)))
''')
case('fixed homogeneous map pairs remain typed','''def run() -> int:
    child=Identifier(line=21)
    pairs: list[tuple[Node | None,Node | None]]=[(child,child),(None,None)]
    copied=py_model_deepcopy(MapLiteral(pairs=pairs))
    total=0
    for key,value in copied.pairs:
        if key is not None:
            total+=key.line
        if value is not None:
            total+=value.line
    return total
''',MAP)
case('single element tuple and immutable default','''@dataclass
class Single(Node):
    pair: tuple[int]=(42,)
def run() -> int:
    copied=py_model_deepcopy(Single())
    value,=copied.pair
    return value
''')
case('nested fixed tuple value clone','''@dataclass
class Nested(Node):
    pair: tuple[tuple[int,str],Node | None]=((40,'ab'),None)
def run() -> int:
    copied=py_model_deepcopy(Nested())
    values,child=copied.pair
    number,text=values
    return number+len(text)
''')
case('one tuple payload call evaluates once','''def take(node: Node) -> Node:
    node.line=node.line+1
    return node
def run() -> int:
    child=Identifier(line=41)
    event=ErrorThrow()
    event.pairs.append(('key',take(child)))
    return child.line
''')
case('cached null branch stays exclusive after mutation','''def amount(value: str | None) -> int:
    result=0
    if value is None:
        value='é😀'
        result=40
    else:
        result=len(value)
    return result
def run() -> int:
    return amount(None)+amount('é😀')
''')
case('terminal nullable else has Unicode semantics','''def amount(value: str | None) -> int:
    if value is None:
        return 40
    else:
        return len(value)
def run() -> int:
    return amount(None)+amount('é😀')
''')
case('quoted tuple annotation remains typed','''@dataclass
class Quoted(Node):
    pair: 'tuple[str | None,Node | None]'=(None,None)
def run() -> int:
    item=Quoted(pair=('ab',Identifier(line=40)))
    copied=py_model_deepcopy(item)
    key,child=copied.pair
    total=0
    if key is not None:
        total+=len(key)
    if child is not None:
        total+=child.line
    return total
''')
case('deep typed tuple edge chain','''def amount(node: Node) -> int:
    if isinstance(node,Identifier):
        return node.line
    for key,child in node.pairs:
        if child is not None:
            return amount(child)
    return 0
def run() -> int:
    node: Node=Identifier(line=42)
    count=0
    while count<64:
        pairs: list[tuple[str | None,Node | None]]=[(None,node)]
        node=ErrorThrow(pairs=pairs)
        count+=1
    copied=py_model_deepcopy(node)
    return amount(copied)
''')
case('signed integer tuple payload boundaries','''@dataclass
class Bounded(Node):
    pair: tuple[int,str]=(2147483647,'')
def run() -> int:
    first=py_model_deepcopy(Bounded())
    second=py_model_deepcopy(Bounded(pair=(-2147483648,'')))
    aa,at=first.pair
    bb,bt=second.pair
    return 42 if aa==2147483647 and bb==-2147483648 else 0
''')
REJECT={
'quoted tuple payload in closure':(declarations({'Node','Identifier'}),'''@dataclass
class Holder(Node):
    pair: 'tuple[int,str]'=(40,'ab')
def run() -> int:
    holder=Holder()
    def inner() -> int:
        return getattr(holder.pair,'item_0')
    return inner()
'''),
 'oversized stored tuple integer':'''def run() -> int:
    pair: tuple[int,str]=(1099511627776,'')
    return 42
''',
 'tuple iteration escapes conditional block':'''def run(flag: bool) -> int:
    pair: tuple[int,str]=(40,'ab')
    pairs: list[tuple[int,str]]=[(42,'cd')]
    if flag:
        for pair in pairs:
            pass
    return pair[0]
''',
 'tuple globals need explicit lowering':'''GLOBAL: tuple[int,str]=(40,'ab')
def run() -> int:
    return GLOBAL[0]
''',
'nested tuple iteration needs flow lowering':'''def run() -> int:
    pairs: list[tuple[int,str]]=[(40,'ab')]
    for index in range(2):
        for pair in pairs:
            pass
    return 42
''',
 'tuple binding escapes loop':'''def run() -> int:
    pairs: list[tuple[int,str]]=[(40,'ab')]
    for pair in pairs:
        pass
    return pair[0]
''',
'loop alias needs flow lowering':'''def run() -> int:
    pairs: list[tuple[int,str]]=[(40,'ab')]
    for pair in pairs:
        alias=pair
    return 42
''',
'variadic tuple function':'''def amount(pair: tuple[int,...]) -> int:
    return 42
def run() -> int:
    return amount((1,2))
''',
'dynamic tuple index':'''def run(index: int) -> int:
    pair: tuple[int,str]=(40,'ab')
    return pair[index]
''',
'nonempty tuple slice':'''def run() -> int:
    pair: tuple[int,str]=(40,'ab')
    other=pair[:1]
    return 42
''',
'index mutation':'''def run() -> int:
    pair: tuple[int,str]=(40,'ab')
    pair[0]=42
    return 42
''',
'private tuple payload':'''def run() -> int:
    pair: tuple[int,str]=(40,'ab')
    return pair.item_0
''',
'private tuple reflection':'''def run() -> int:
    pair: tuple[int,str]=(40,'ab')
    return getattr(pair,'item_0')
''',
'identity on tuple':'''def run() -> int:
    pair: tuple[int,str]=(40,'ab')
    return 42 if pair is pair else 0
''',
'wrong tuple arity':'''def amount(pair: tuple[int,str]) -> int:
    return 42
def run() -> int:
    return amount((42,))
''',
'wrong object payload type':'''def run() -> int:
    event=ErrorThrow()
    event.pairs.append(('name','wrong'))
    return 42
''',
'nullable tuple not certified':'''@dataclass
class OptionalPair(Node):
    pair: tuple[int,str] | None=None
def run() -> int:
    return 42
''',
'multiple tuple effects require sequencing':'''def take(node: Node) -> Node:
    node.line=node.line+1
    return node
def run() -> int:
    child=Identifier()
    event=ErrorThrow()
    event.pairs.append((take(child),take(child)))
    return 42
''',
'nested tuple closure':'''def run() -> int:
    pair: tuple[int,str]=(40,'ab')
    def inner() -> int:
        return pair[0]
    return inner()
''',
'comprehension shadows tuple local':'''def run() -> int:
    pair: tuple[int,str]=(40,'ab')
    values=[pair[0] for pair in ['x']]
    return 42
''',
'variadic tuple storage':'''@dataclass
class Variable(Node):
    pairs: tuple[int,...]=()
def run() -> int:
    return 42
''',
}
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=pathlib.Path)
    parser.add_argument('--sanitize',action='store_true')
    args=parser.parse_args()
    if args.output:args.output.mkdir(parents=True,exist_ok=True)
    results=[]
    for number,(label,source) in enumerate(CASES.items()):
        try:
            ns={};exec(source,ns);expected=ns['run']();assert expected==42,expected
            u=convert(source,label,strict=True,closed_model=True)
            if args.output:
                (args.output/f'case-{number}.py').write_text(source)
                (args.output/f'case-{number}.u').write_text(u)
            if args.sanitize:
                c,errors,_=transpile(u,run_optimizations=False);assert not errors,errors
                with tempfile.TemporaryDirectory() as tmp:
                    tmp=pathlib.Path(tmp);(tmp/'generated.c').write_text(c)
                    (tmp/'harness.c').write_text('#include "generated.c"\nint main(void){printf("%d\\n",u_run());return 0;}\n')
                    subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O0','-fsanitize=address,undefined','-fno-sanitize-recover=all','-fno-omit-frame-pointer','-no-pie','-I',str(ROOT/'u2c/runtime'),str(tmp/'harness.c'),'-lm','-o',str(tmp/'native')],capture_output=True,check=True,timeout=60)
                    result=subprocess.run([str(tmp/'native')],capture_output=True,text=True,check=True,timeout=10,env={**os.environ,'ASAN_OPTIONS':'detect_leaks=0','UBSAN_OPTIONS':'halt_on_error=1'})
                    assert int(result.stdout)==expected,result.stdout
                    if args.output:(args.output/f'case-{number}.c').write_text(c)
                print('PASS',label,'ASan/UBSan',flush=True)
            else:run_native(label,u,expected)
            results.append({'case':label,'status':'PASS','sanitized':args.sanitize})
        except Exception as exc:
            results.append({'case':label,'status':'FAIL','detail':repr(exc),'stderr':str(getattr(exc,'stderr',''))[-2500:]})
            print('FAIL',results[-1],flush=True)
    for label,body in REJECT.items():
        base,body=body if isinstance(body,tuple) else (BASE,body)
        try:
            u=convert(base+body,label,strict=True,closed_model=True)
            errors,*_=lint(u)
            if errors:raise ValueError('\n'.join(errors))
        except ValueError as exc:
            results.append({'case':label,'status':'EXPECTED_REJECTION','detail':str(exc)})
            print('PASS rejects',label,flush=True)
        else:
            results.append({'case':label,'status':'FAIL','detail':'unexpected acceptance'})
            print('FAIL accepts',label,flush=True)
    if args.output:(args.output/'summary.json').write_text(json.dumps(results,indent=2)+'\n')
    return int(any(r['status']=='FAIL' for r in results))
if __name__=='__main__':sys.exit(main())
