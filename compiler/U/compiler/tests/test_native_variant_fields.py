"""Python/native differential for conflicting production AST field layouts.

A typed subset, with ambiguous accesses and unsupported flows rejected. No
full parser or arbitrary Python attribute/exception coverage is claimed.
"""
import argparse,ast,json,os,pathlib,subprocess,sys,tempfile
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT,convert,run_native,transpile
from u2c.linter import lint
module=ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
names={'Node','Block','Identifier','ErrorDispatch','EventHandler','ErrorThrow','MapLiteral','TypeTest'}
BASE='from dataclasses import dataclass,field\nfrom typing import List,Optional\nfrom copy import deepcopy as py_model_deepcopy\n'+'\n'.join(ast.unparse(n) for n in module.body if isinstance(n,ast.ClassDef) and n.name in names)+'\n'
CASES={}
def case(label,body,base=BASE):CASES[label]=base+body
case('production handler null empty and fresh defaults','''def amount(node: Node) -> int:
    if isinstance(node,ErrorDispatch):
        return len(node.handlers)
    if isinstance(node,EventHandler):
        values=node.handlers
        if values is not None:
            return len(values)
        return 40
    return 0
def run() -> int:
    first=ErrorDispatch()
    second=ErrorDispatch()
    first.handlers.append(Identifier())
    empty: list[Node | None]=[]
    events=EventHandler(handlers=empty)
    return amount(first)+amount(EventHandler())+amount(events)+1 if len(second.handlers)==0 else 0
''')
case('cyclic handlers in mixed variant graph','''def amount(node: Node) -> int:
    if isinstance(node,ErrorDispatch):
        return len(node.handlers)
    if isinstance(node,EventHandler):
        values=node.handlers
        if values is not None:
            return len(values)
        return 40
    return 0
def run() -> int:
    first=ErrorDispatch()
    first.handlers.append(first)
    children: list[Node | None]=[Identifier(line=2)]
    nodes: list[Node | None]=[first,EventHandler(),EventHandler(handlers=children)]
    copied=py_model_deepcopy(Block(body=nodes))
    total=0
    for node in copied.body:
        if node is not None:
            total+=amount(node)
    first_copy=copied.body[0]
    if isinstance(first_copy,ErrorDispatch):
        link=first_copy.handlers[0]
        if link is not None:
            return total if id(link)==id(first_copy) and id(first_copy)!=id(first) else 0
    return 0
''')
case('shared optional and nonnull list clone memo','''def run() -> int:
    children: list[Node | None]=[Identifier(line=40)]
    first=ErrorDispatch(handlers=children)
    second=EventHandler(handlers=children)
    nodes: list[Node | None]=[first,second]
    copied=py_model_deepcopy(Block(body=nodes))
    aa=copied.body[0]
    bb=copied.body[1]
    if isinstance(aa,ErrorDispatch):
        if isinstance(bb,EventHandler):
            values=bb.handlers
            if values is not None:
                aa.handlers.append(None)
                return 42 if len(values)==2 and len(children)==1 else 0
    return 0
''')
case('distinct empty optional lists remain distinct','''def run() -> int:
    first: list[Node | None]=[]
    second: list[Node | None]=[]
    nodes: list[Node | None]=[EventHandler(handlers=first),EventHandler(handlers=second)]
    copied=py_model_deepcopy(Block(body=nodes))
    aa=copied.body[0]
    bb=copied.body[1]
    if isinstance(aa,EventHandler):
        if isinstance(bb,EventHandler):
            left=aa.handlers
            right=bb.handlers
            if left is not None:
                if right is not None:
                    left.append(None)
                    return 42 if len(right)==0 and len(first)==0 else 0
    return 0
''')
case('both real pair layouts in one family','''def amount(node: Node) -> int:
    total=0
    if isinstance(node,ErrorThrow):
        for key,value in node.pairs:
            if key is not None:
                total+=len(key)
            if value is not None:
                total+=value.line
    if isinstance(node,MapLiteral):
        for key,value in node.pairs:
            if key is not None:
                total+=key.line
            if value is not None:
                total+=value.line
    return total
def run() -> int:
    child=Identifier(line=10)
    named: list[tuple[str | None,Node | None]]=[('é😀',child),(None,None)]
    mapped: list[tuple[Node | None,Node | None]]=[(child,child)]
    nodes: list[Node | None]=[ErrorThrow(pairs=named),MapLiteral(pairs=mapped)]
    copied=py_model_deepcopy(Block(body=nodes))
    total=0
    for node in copied.body:
        if node is not None:
            total+=amount(node)
    return total+10
''')
case('shared object across incompatible pair layouts','''def run() -> int:
    child=Identifier(line=20)
    named: list[tuple[str | None,Node | None]]=[('key',child)]
    mapped: list[tuple[Node | None,Node | None]]=[(child,child)]
    nodes: list[Node | None]=[ErrorThrow(pairs=named),MapLiteral(pairs=mapped)]
    copied=py_model_deepcopy(Block(body=nodes))
    aa=copied.body[0]
    bb=copied.body[1]
    if isinstance(aa,ErrorThrow):
        if isinstance(bb,MapLiteral):
            named_pair=aa.pairs[0]
            map_pair=bb.pairs[0]
            first=named_pair[1]
            second=map_pair[0]
            if first is not None:
                if second is not None:
                    first.line=21
                    return first.line+second.line if id(first)==id(second) and child.line==20 else 0
    return 0
''')
case('reassign receiver selects new storage','''def run() -> int:
    value: Node=ErrorDispatch()
    total=0
    if isinstance(value,ErrorDispatch):
        value.handlers.append(None)
        total=len(value.handlers)
    value=EventHandler()
    if isinstance(value,EventHandler):
        handlers=value.handlers
        if handlers is None:
            total+=41
    return total
''')
case('variant argument return and aliases','''def make() -> ErrorDispatch:
    return ErrorDispatch()
def amount(node: ErrorDispatch) -> int:
    node.handlers.append(None)
    alias=node
    return len(alias.handlers)
def run() -> int:
    return 40+amount(make())+amount(make())
''')
case('negative subtype arm preserves alternate layout','''def amount(node: ErrorDispatch | EventHandler) -> int:
    if not isinstance(node,EventHandler):
        return len(node.handlers)
    handlers=node.handlers
    if handlers is None:
        return 40
    return len(handlers)
def run() -> int:
    return amount(ErrorDispatch())+amount(EventHandler())+2
''')
case('same field name in unrelated peer class','''class Peer:
    def __init__(self, handlers: int=40):
        self.handlers=handlers
def run() -> int:
    item=Peer()
    first=ErrorDispatch()
    return item.handlers+len(first.handlers)+2
''')
case('borrowed tuple survives guarded scope cleanup','''def run() -> int:
    pairs: list[tuple[str | None,Node | None]]=[('abc',None)]
    node=ErrorThrow(pairs=pairs)
    total=0
    if len('x')==1:
        pair=node.pairs[0]
        key=pair[0]
        if key is not None:
            total=len(key)
    again=node.pairs[0]
    text=again[0]
    if text is not None:
        return total+len(text)+36
    return 0
''')
case('subtype guard inside typed graph iteration','''def run() -> int:
    nodes: list[Node | None]=[ErrorDispatch(),EventHandler()]
    root=py_model_deepcopy(Block(body=nodes))
    total=0
    for node in root.body:
        if isinstance(node,ErrorDispatch):
            node.handlers.append(None)
            total+=len(node.handlers)
        if isinstance(node,EventHandler):
            values=node.handlers
            if values is None:
                total+=41
    return total
''')
case('overridden scalar field types keep separate defaults','''def amount(value: Base) -> int:
    if isinstance(value,Child):
        return len(value.value)
    return value.value
def run() -> int:
    first=py_model_deepcopy(Base())
    second=py_model_deepcopy(Child())
    return amount(first)+amount(second)
''','''from dataclasses import dataclass
from copy import deepcopy as py_model_deepcopy
@dataclass
class Base:
    value: int=40
@dataclass
class Child(Base):
    value: str='ab'
''')
case('typed peer object field retains aliases','''class Peer:
    def __init__(self,value: int=40):
        self.value=value
@dataclass
class Typed(Node):
    spec: Peer | None=None
def run() -> int:
    peer=Peer()
    item=Typed(spec=peer)
    alias=item.spec
    if alias is None:
        return 0
    alias.value=alias.value+1
    return alias.value+1 if peer.value==41 else 0
''')
OPTIONAL='''from dataclasses import dataclass,field
from copy import deepcopy as py_model_deepcopy
@dataclass
class Base:
    items: dict[str,list[int]] | None=None
@dataclass
class Child(Base):
    items: dict[str,list[int]]=field(default_factory=dict)
'''
case('optional map shares nested list memo','''def run() -> int:
    shared: list[int]=[40]
    values: dict[str,list[int]]={}
    values['key']=shared
    item=Base(items=values)
    copied=py_model_deepcopy(item)
    result=copied.items
    if result is None:
        return 0
    part=result['key']
    part.append(2)
    return part[0]+part[1] if len(shared)==1 else 0
''',OPTIONAL)
case('optional map null and empty stay distinct','''def run() -> int:
    missing=py_model_deepcopy(Base())
    empty: dict[str,list[int]]={}
    present=py_model_deepcopy(Base(items=empty))
    none_items=missing.items
    items=present.items
    if none_items is None:
        if items is not None:
            return 42 if len(items)==0 else 0
    return 0
''',OPTIONAL)
case('nonnull loop entry remains valid under node constructor writes','''def advance(node: Node | None) -> Node:
    if node is None:
        return Identifier(line=42)
    while node.line<42:
        node=Identifier(line=node.line+1)
    return node
def run() -> int:
    result=advance(Identifier(line=40))
    return result.line
''')
case('continue null guard proves a following node argument','''def amount(node: Node) -> int:
    return node.line
def count(nodes: list[Node | None]) -> int:
    total=0
    for node in nodes:
        if node is None:
            continue
        total+=amount(node)
    return total
def run() -> int:
    nodes: list[Node | None]=[None,Identifier(line=42)]
    return count(nodes)
''')
case('fixed tuple loop bindings preserve distinct variant fields','''def amount(values: list[tuple[ErrorDispatch,EventHandler]]) -> int:
    total=0
    for first,second in values:
        parts=second.handlers
        if parts is None:
            total+=len(first.handlers)+40
    return total
def run() -> int:
    first=ErrorDispatch()
    first.handlers.append(None)
    second=EventHandler()
    values: list[tuple[ErrorDispatch,EventHandler]]=[(first,second)]
    return amount(values)+1
''')
case('fixed tuple assignment retains precise variant contracts','''def amount(value: tuple[ErrorDispatch,EventHandler]) -> int:
    first,second=value
    parts=second.handlers
    if parts is None:
        return len(first.handlers)+40
    return 0
def run() -> int:
    first=ErrorDispatch()
    first.handlers.append(None)
    second=EventHandler()
    value: tuple[ErrorDispatch,EventHandler]=(first,second)
    return amount(value)+1
''')
REJECT={
'peer object copy needs its own memo lifecycle':'''class Peer:
    def __init__(self,value: int=40):
        self.value=value
@dataclass
class Typed(Node):
    spec: Peer | None=None
def run() -> int:
    item=py_model_deepcopy(Typed(spec=Peer()))
    return 42
''',
'wrong variant in explicitly typed list':'''def amount(nodes: list[ErrorDispatch]) -> int:
    return len(nodes)
def run() -> int:
    nodes: list[ErrorDispatch]=[EventHandler()]
    return amount(nodes)
''',
'wrong variant appended to typed list':'''def run() -> int:
    nodes: list[ErrorDispatch]=[]
    nodes.append(EventHandler())
    return 42
''',
'wrong variant written through list index':'''def run() -> int:
    nodes: list[ErrorDispatch]=[ErrorDispatch()]
    nodes[0]=EventHandler()
    return 42
''',
'wrong variant in object member assignment':'''@dataclass
class Holder(Node):
    part: ErrorDispatch | None=None
def run() -> int:
    item=Holder()
    item.part=EventHandler()
    return 42
''',
'invariant container argument':'''def amount(nodes: list[ErrorDispatch]) -> int:
    node=nodes[0]
    return len(node.handlers)
def run() -> int:
    nodes: list[Node]=[EventHandler()]
    return amount(nodes)
''',
'wrong variant constructor member':'''@dataclass
class Holder(Node):
    part: ErrorDispatch | None=None
def run() -> int:
    return 42 if Holder(part=EventHandler()) is not None else 0
''',
'shadowed model factory function':'''def make() -> ErrorDispatch:
    return ErrorDispatch()
def alternate() -> EventHandler:
    return EventHandler()
def run() -> int:
    make=alternate
    return len(make().handlers)
''',
'ambiguous base handler read':'''def amount(node: Node) -> int:
    return len(node.handlers)
def run() -> int:
    return amount(ErrorDispatch())
''',
'variant binding changed after proof':'''def run() -> int:
    node: Node=ErrorDispatch()
    if isinstance(node,ErrorDispatch):
        node=EventHandler()
        return len(node.handlers)
    return 42
''',
'mixed assignments need a fresh subtype proof':'''def run() -> int:
    node: Node=ErrorDispatch()
    if len('x')==1:
        node=EventHandler()
    return len(node.handlers)
''',
'invalid variant argument':'''def amount(node: ErrorDispatch) -> int:
    return len(node.handlers)
def run() -> int:
    return amount(EventHandler())
''',
'invalid variant return':'''def make() -> ErrorDispatch:
    return EventHandler()
def run() -> int:
    return len(make().handlers)
''',
'invalid annotated receiver':'''def run() -> int:
    node: ErrorDispatch=EventHandler()
    return len(node.handlers)
''',
'private storage field':'''def run() -> int:
    node=ErrorDispatch()
    return len(node.py_model_slot_handlers_1)
''',
'conflicting field reflection':'''def run() -> int:
    node=ErrorDispatch()
    return len(getattr(node,'handlers'))
''',
'conflicting field in closure':'''def run() -> int:
    node=ErrorDispatch()
    def amount() -> int:
        return len(node.handlers)
    node=EventHandler()
    return amount()
''',
'loop reuses stale subtype proof':'''def run() -> int:
    node: Node=ErrorDispatch()
    for index in range(2):
        result=len(node.handlers)
        node=EventHandler()
    return result
''',
'conflicting field in lambda':'''def run() -> int:
    node=ErrorDispatch()
    callback=lambda: len(node.handlers)
    return callback()
''',
'conflicting field in comprehension':'''def run() -> int:
    node=ErrorDispatch()
    lengths=[len(node.handlers) for index in range(2)]
    return len(lengths)
''',
}
REJECT.update({
'unknown conditional write cannot regain a subtype proof':'''def run() -> int:
    node=ErrorDispatch()
    if len('x')==1:
        node=object()
    return len(node.handlers)
''',
'unknown loop write propagates through aliases':'''def run() -> int:
    first=ErrorDispatch()
    second=ErrorDispatch()
    for step in range(2):
        first=second
        second=object()
    return len(first.handlers)
''',
'break does not leak a nonnull proof past a null write':'''def amount(node: Node) -> int:
    return node.line
def run() -> int:
    node: Node | None=Identifier()
    while True:
        node=None
        if node is None:
            break
    return amount(node)
''',
'continue does not erase a null exit possibility':'''def amount(node: Node) -> int:
    return node.line
def run() -> int:
    node: Node | None=Identifier()
    for step in range(1):
        node=None
        if node is None:
            continue
    return amount(node)
''',
'fixed tuple assignment checks existing subtype annotation':'''def run() -> int:
    first: ErrorDispatch=ErrorDispatch()
    pair: tuple[EventHandler,Node]=(EventHandler(),Node())
    first,other=pair
    return 42
''',
'for binding does not narrow a mutable root list to a leaf':'''def run(values: list[Node]) -> int:
    first: ErrorDispatch=ErrorDispatch()
    for first in values:
        pass
    return 42
''',
})

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=pathlib.Path)
    parser.add_argument('--sanitize',action='store_true')
    args=parser.parse_args()
    if args.output:args.output.mkdir(parents=True,exist_ok=True)
    results=[]
    for number,(label,source) in enumerate(CASES.items()):
        try:
            namespace={};exec(source,namespace);expected=namespace['run']();assert expected==42,expected
            u=convert(source,label,strict=True,closed_model=True)
            if args.output:
                (args.output/f'case-{number}.py').write_text(source)
                (args.output/f'case-{number}.u').write_text(u)
            if args.sanitize:
                c,errors,_=transpile(u,run_optimizations=False);assert not errors,errors
                with tempfile.TemporaryDirectory() as directory:
                    directory=pathlib.Path(directory);(directory/'generated.c').write_text(c)
                    (directory/'harness.c').write_text('#include "generated.c"\nint main(void){printf("%d\\n",u_run());return 0;}\n')
                    subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O0','-fsanitize=address,undefined','-fno-sanitize-recover=all','-fno-omit-frame-pointer','-no-pie','-I',str(ROOT/'u2c/runtime'),str(directory/'harness.c'),'-lm','-o',str(directory/'native')],capture_output=True,check=True,timeout=60)
                    result=subprocess.run([str(directory/'native')],capture_output=True,text=True,check=True,timeout=10,env={**os.environ,'ASAN_OPTIONS':'detect_leaks=0','UBSAN_OPTIONS':'halt_on_error=1'})
                    assert int(result.stdout)==expected,result.stdout
                    if args.output:(args.output/f'case-{number}.c').write_text(c)
                print('PASS',label,'ASan/UBSan',flush=True)
            else:run_native(label,u,expected)
            results.append({'case':label,'status':'PASS','sanitized':args.sanitize})
        except Exception as error:
            results.append({'case':label,'status':'FAIL','detail':repr(error),'stderr':str(getattr(error,'stderr',''))[-2500:]})
            print('FAIL',results[-1],flush=True)
    for label,body in REJECT.items():
        try:
            u=convert(BASE+body,label,strict=True,closed_model=True)
            errors,*_=lint(u)
            if errors:raise ValueError('\n'.join(errors))
        except ValueError as error:
            results.append({'case':label,'status':'EXPECTED_REJECTION','detail':str(error)})
            print('PASS rejects',label,flush=True)
        else:
            results.append({'case':label,'status':'FAIL','detail':'unexpected acceptance'})
            print('FAIL accepts',label,flush=True)
    if args.output:(args.output/'summary.json').write_text(json.dumps(results,indent=2)+'\n')
    return int(any(r['status']=='FAIL' for r in results))
if __name__=='__main__':sys.exit(main())
