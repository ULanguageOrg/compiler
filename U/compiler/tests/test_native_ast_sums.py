"""Exact production Node/int AST fields through strict tagged model lowering.

Reference Python and native U must agree; unsupported operations reject
separately. This covers a typed AST subset, not the complete compiler.
"""
import argparse
import ast
import json
import os
import pathlib
import subprocess
import sys
import tempfile
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT,convert,run_native,transpile

module=ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
NAMES={'Node','Identifier','AsyncYield','Block','Member'}
BASE='from dataclasses import dataclass, field\nfrom copy import deepcopy as py_model_deepcopy\n'+'\n'.join(ast.unparse(n) for n in module.body if isinstance(n,ast.ClassDef) and n.name in NAMES)+'\n'
CASES={
'zero null and object are distinct': '''def amount(event: AsyncYield) -> int:
    value=event.ms
    if value is None:
        return 1
    if isinstance(value,int):
        return 20 if value==0 else value
    return value.line
def run() -> int:
    return amount(AsyncYield())+amount(AsyncYield(ms=0))+amount(AsyncYield(ms=Identifier(line=21)))
''',
'guarded root and integer arms': '''def amount(value: Node | int | None) -> int:
    if isinstance(value,Node):
        return value.line
    if isinstance(value,int):
        return value
    return 0
def run() -> int:
    return amount(Identifier(line=40))+amount(2)+amount(None)
''',
'subtype failure retains the object arm': '''def amount(value: Node | int | None) -> int:
    if isinstance(value,Identifier):
        return len(value.name)
    if value is None:
        return 0
    if isinstance(value,int):
        return value
    return value.line
def run() -> int:
    return amount(Identifier(name='ab'))+amount(Block(line=38))+amount(None)+amount(2)
''',
'object predicate subject executes once': '''def take(node: Node) -> Node | int | None:
    node.line=node.line+1
    return node
def run() -> int:
    node=Identifier(line=41)
    if isinstance(take(node),Identifier):
        return node.line
    return 0
''',
'null test subject executes once': '''def take(node: Node) -> Node | int | None:
    node.line=node.line+1
    return node
def run() -> int:
    node=Identifier(line=41)
    if take(node) is None:
        return 0
    return node.line
''',
'object aliases cross sum fields': '''def run() -> int:
    original=Identifier(line=20)
    first=AsyncYield(ms=original)
    second=AsyncYield(ms=original)
    value=first.ms
    if isinstance(value,Node):
        value.line=value.line+1
        other=second.ms
        if isinstance(other,Node):
            return other.line+original.line
    return 0
''',
'field reassignment leaves prior value intact': '''def run() -> int:
    event=AsyncYield(ms=Identifier(line=40))
    snapshot=event.ms
    event.ms=2
    current=event.ms
    if isinstance(snapshot,Node):
        if isinstance(current,int):
            return snapshot.line+current
    return 0
''',
'local arm transitions and integer augmented assignment': '''def run() -> int:
    value: Node | int | None=None
    value=Identifier(line=20)
    first=value.line
    value=21
    value+=1
    return first+value
''',
'loop rechecks tag after reassignment': '''def run() -> int:
    value: Node | int | None=1
    while isinstance(value,int):
        if value<3:
            value+=1
        else:
            value=Identifier(line=42)
    if isinstance(value,Node):
        return value.line
    return 0
''',
'cyclic sum graph cloning': '''def run() -> int:
    original=AsyncYield()
    original.ms=original
    copied=py_model_deepcopy(original)
    value=copied.ms
    if isinstance(value,Node):
        if id(value)==id(copied) and id(copied)!=id(original):
            return 42
    return 0
''',
'shared child across sum and ordinary edges': '''def run() -> int:
    child=Identifier(line=40)
    event=AsyncYield(ms=child)
    children: list[Node | None]=[event,child]
    original=Block(body=children)
    copied=py_model_deepcopy(original)
    first=copied.body[0]
    second=copied.body[1]
    if first is None:
        return 0
    if second is None:
        return 0
    value=first.ms
    if isinstance(value,Node):
        if id(value)==id(second) and id(value)!=id(child):
            return value.line+2
    return 0
''',
'nullable sum to nonnull sum after guard': '''def require(value: Node | int | None) -> Node | int:
    if value is None:
        return 42
    return value
def amount(value: Node | int) -> int:
    if isinstance(value,int):
        return value
    return value.line
def run() -> int:
    return amount(require(Identifier(line=40)))+amount(require(2))
''',
'post init changes sum and clone bypasses hook': '''@dataclass
class Timed(AsyncYield):
    count: int=0
    def __post_init__(self) -> None:
        self.count=self.count+1
        value=self.ms
        if isinstance(value,int):
            self.ms=value+2
def run() -> int:
    event=Timed(ms=40)
    copied=py_model_deepcopy(event)
    value=copied.ms
    if isinstance(value,int):
        return value if copied.count==1 else 0
    return 0
''',
'compatible union return and keyword argument': '''def choose(flag: bool) -> Node | int | None:
    if flag:
        return Identifier(line=40)
    return 2
def amount(value: Node | int | None) -> int:
    if value is None:
        return 0
    if isinstance(value,int):
        return value
    return value.line
def run() -> int:
    return amount(value=choose(True))+amount(value=choose(False))
''',
}
CASES['wide comparison constant is not a stored payload'] = '''def run() -> int:
    event=AsyncYield(ms=42)
    value=event.ms
    if isinstance(value,int):
        return value if value<=4294967295 else 0
    return 0
'''
CASES['signed integer payload boundaries'] = '''def run() -> int:
    first=AsyncYield(ms=2147483647)
    second=AsyncYield(ms=-2147483648)
    aa=first.ms
    bb=second.ms
    if isinstance(aa,int):
        if isinstance(bb,int):
            return 42 if aa==2147483647 and bb==-2147483648 else 0
    return 0
'''
CASES['nullable object input lifts once'] = '''def amount(value: Node | None) -> int:
    event=AsyncYield(ms=value)
    part=event.ms
    if part is None:
        return 2
    if isinstance(part,Node):
        return part.line
    return 0
def run() -> int:
    return amount(Identifier(line=40))+amount(None)
'''
CASES['nullable integer input keeps zero distinct'] = '''def amount(value: int | None) -> int:
    event=AsyncYield(ms=value)
    part=event.ms
    if part is None:
        return 2
    if isinstance(part,int):
        return part+40
    return 0
def run() -> int:
    return amount(0)+amount(None)
'''
CASES['type tuples retain subtype semantics'] = '''def amount(value: Node | int | None) -> int:
    if isinstance(value,(Identifier,Block)):
        return value.line
    if isinstance(value,Node):
        return value.col
    return 0
def run() -> int:
    return amount(Identifier(line=20))+amount(Member(col=22))
'''
CASES['model method accepts tagged value'] = '''@dataclass
class Counter:
    number: int=40
    def amount(self,value: Counter | int | None) -> int:
        if value is None:
            return 0
        if isinstance(value,int):
            return value
        return value.number
@dataclass
class CounterChild(Counter):
    extra: int=0
def run() -> int:
    item=CounterChild()
    return item.amount(item)+item.amount(2)
'''.replace('value: Counter | int | None', 'value: "Counter | int | None"')
REJECT={
'unproven arithmetic': '''def run(event: AsyncYield) -> int:
    value=event.ms
    return value+2
''',
'repeated mutable field is not a local proof': '''def run(event: AsyncYield) -> int:
    if isinstance(event.ms,int):
        return event.ms+2
    return 0
''',
'bool is not an admitted integer payload': '''def run() -> int:
    event=AsyncYield(ms=True)
    return 42
''',
'string is not an admitted payload': '''def run() -> int:
    event=AsyncYield(ms='42')
    return 42
''',
'opaque identity': '''def run(event: AsyncYield) -> int:
    value=event.ms
    return 42 if value is value else 0
''',
'forged payload attribute': '''def run(event: AsyncYield) -> int:
    return event.py_sum_tag
''',
'nullable transfer without proof': '''def amount(value: Node | int) -> int:
    return 42
def run(event: AsyncYield) -> int:
    return amount(event.ms)
''',
'loop cannot reuse an invalidated proof': '''def run(flag: bool) -> int:
    value: Node | int | None=Identifier(line=42)
    while flag:
        result=value.line
        value=0
        flag=False
    return 42
''',
'call result requires explicit proof': '''def pick(event: AsyncYield) -> Node | int | None:
    return event.ms
def run(event: AsyncYield) -> int:
    return pick(event).line
''',
'dynamic sum default': '''def amount(value: Node | int=Identifier()) -> int:
    return 42
def run() -> int:
    return amount()
''',
}

REJECT.update({
'oversized integer payload': '''def run() -> int:
    event=AsyncYield(ms=1099511627776)
    return 42
''',
'oversized integer through local': '''def run() -> int:
    value=1099511627776
    event=AsyncYield(ms=value)
    return 42
''',
'lambda shadowing needs scoped lowering': '''def run() -> int:
    value: Node | int=42
    callback=lambda value: value
    return callback(42)
''',
'comprehension shadowing needs scoped lowering': '''def run() -> int:
    value: Node | int=42
    values=[value for value in [1,2]]
    return 42
''',
'global sum storage needs explicit lowering': '''GLOBAL: Node | int=42
def run() -> int:
    return GLOBAL
''',
'shadowed type predicate': '''def run(isinstance: int) -> int:
    value: Node | int=42
    return value
''',
'constructed variant has no sum field': '''def run() -> int:
    node=Identifier()
    value=node.ms
    return 42
''',
'constructed variant has no block body': '''def run() -> int:
    node=Identifier()
    return len(node.body)
''',
'assignment expressions cannot retain a stale proof': '''def run() -> int:
    value: Node | int | None=None
    if (value:=0):
        return 0
    return 42 if value is None else 0
''',
'effectful member receiver needs ordered lowering': '''def take(node: Node) -> Node:
    return node
def amount() -> int:
    return 42
def run() -> int:
    node=AsyncYield()
    take(node).ms=amount()
    return 42
''',
'multiple argument effects need ordered lowering': '''def tick(node: Node) -> int:
    node.line=node.line+1
    return node.line
def run() -> int:
    node=Identifier()
    event=AsyncYield(line=tick(node),ms=tick(node))
    return 42
''',
'required keywords cannot reorder effects': '''def amount(first: int,second: Node | int) -> int:
    return first
def run() -> int:
    return amount(second=42,first=0)
''',
})

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=pathlib.Path)
    parser.add_argument('--sanitize',action='store_true')
    args=parser.parse_args()
    if args.output:args.output.mkdir(parents=True,exist_ok=True)
    results=[]
    for number,(label,body) in enumerate(CASES.items()):
        source=BASE+body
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
        try:convert(BASE+body,label,strict=True,closed_model=True)
        except ValueError as exc:
            results.append({'case':label,'status':'EXPECTED_REJECTION','detail':str(exc)})
            print('PASS rejects',label,flush=True)
        else:
            results.append({'case':label,'status':'FAIL','detail':'unexpected acceptance'})
            print('FAIL accepts',label,flush=True)
    if args.output:(args.output/'summary.json').write_text(json.dumps(results,indent=2)+'\n')
    return int(any(r['status']=='FAIL' for r in results))

if __name__=='__main__':sys.exit(main())
