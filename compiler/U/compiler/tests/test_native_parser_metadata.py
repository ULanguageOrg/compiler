"""Production AST metadata and dataclass init=False lifecycle, strict native subset.

No parser body is substituted. This checks real declarations and _mk_call plus
complete Parser initialization, not complete native grammar or bootstrap.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_ast_text_parts import main as run_cases
from test_native_token_literals import TOKEN
nodes=ast.parse((ROOT/'u2c/ast_nodes.py').read_text());tree=ast.parse((ROOT/'u2c/parser.py').read_text())
parser=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Parser')
init=next(n for n in parser.body if isinstance(n,ast.FunctionDef) and n.name=='__init__')
make_call=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_mk_call')
NAMES={'ModType','Node','Block','FuncDecl','ClassDecl','Call','Assignment','TemplateLiteral','Import','Identifier','Literal'}
BASE='from __future__ import annotations\nfrom dataclasses import dataclass,field\nfrom typing import List,Optional\n'+'\n'.join(ast.unparse(n) for n in nodes.body if isinstance(n,ast.ClassDef) and n.name in NAMES)+'\n'+TOKEN+'\nclass Parser:\n'+'\n'.join('    '+line for line in ast.unparse(init).splitlines())+'\n'+ast.unparse(make_call)+'\n'
CASES={
'production positional constructor ignores init=False metadata':'''def run() -> int:
    child=Identifier('Identifier',7,9,'kept')
    return 42 if child.line==7 and child.col==9 and child.name=='kept' and not child._raw else 0
''',
'production function metadata factories remain independent':'''def run() -> int:
    first=FuncDecl(name='a')
    second=FuncDecl(name='b')
    first.event_types.append('Event')
    first.is_ai=True
    first.is_abstract=True
    return 42 if len(first.event_types)==1 and len(second.event_types)==0 and first.is_ai and first.is_abstract and not second.is_ai and not second.is_abstract else 0
''',
'production class parent argument factories remain independent':'''def run() -> int:
    first=ClassDecl(name='A')
    second=ClassDecl(name='B')
    first.parent_type_args.append('T')
    return 42 if first.parent_type_args[0]=='T' and len(second.parent_type_args)==0 else 0
''',
'production scalar metadata defaults and writes stay typed':'''def run() -> int:
    assignment=Assignment()
    template=TemplateLiteral()
    call=Call()
    child=Identifier()
    before=not assignment.force_materialize and not template.invoked and not call.explicit_z and not child._raw
    assignment.force_materialize=True
    template.invoked=True
    call.explicit_z=True
    child._raw=True
    return 42 if before and assignment.force_materialize and template.invoked and call.explicit_z and child._raw else 0
''',
'production connection metadata preserves null and text':'''def run() -> int:
    template=TemplateLiteral()
    event=Import()
    before=template.connection is None and event.connection is None
    template.connection='é😀'
    event.connection='db'
    text=template.connection
    other=event.connection
    if text is None:
        return 0
    if other is None:
        return 0
    return 42 if before and len(text)+len(other)==4 else 0
''',
'actual named argument helper retains nonempty map alias and resets parser':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    child=Identifier(line=42)
    values=parser._last_named_args
    values['kept']=child
    call=Call()
    event=_mk_call(call,parser)
    values['null']=None
    item=event.named_args['kept']
    if item is None:
        return 0
    return 42 if id(item)==id(child) and len(event.named_args)==2 and len(parser._last_named_args)==0 and id(event)==id(call) else 0
''',
'actual empty named argument helper creates separate maps':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    before=parser._last_named_args
    call=Call()
    event=_mk_call(call,parser)
    before['old']=None
    parser._last_named_args['new']=None
    return 42 if len(before)==1 and len(parser._last_named_args)==1 and len(event.named_args)==0 else 0
''',
'inherited init=False factory is initialized before actual hook':'''@dataclass
class Marked(Identifier):
    events: list[int]=field(default_factory=list,init=False,repr=False,compare=False)
    count: int=field(default=20,init=False,repr=False,compare=False)
    def __post_init__(self) -> None:
        self.events.append(self.count)
        self.count=self.count+2
def run() -> int:
    first=Marked(name='a')
    second=Marked(name='b')
    first.events.append(99)
    return first.events[0]+second.count if len(first.events)==2 and len(second.events)==1 else 0
''',
'enumerated text retains string proof when entering model sum':'''def build(chunks: list[str],child: Node) -> TemplateLiteral:
    parts: list[str | Node]=[]
    for index,chunk in enumerate(chunks):
        if index % 2 == 0:
            parts.append(chunk)
        else:
            parts.append(child)
    return TemplateLiteral(parts=parts)
def run() -> int:
    chunks: list[str]=['ab','ignored','cd']
    child=Identifier(line=38)
    event=build(chunks,child)
    total=0
    for part in event.parts:
        if isinstance(part,str):
            total+=len(part)
        else:
            total+=part.line
    return total
''',
}
REJECT={
'metadata cannot enter positional constructor':'def run() -> int:\n    child=Identifier("Identifier",1,2,"x",True)\n    return 42\n',
'metadata cannot enter keyword constructor':'def run() -> int:\n    child=Identifier(_raw=True)\n    return 42\n',
'factory metadata cannot enter constructor':'def run() -> int:\n    event=FuncDecl(event_types=["Event"])\n    return 42\n',
'wrong named argument child remains rejected':'def run() -> int:\n    event=Call()\n    event.named_args["bad"]=42\n    return 42\n',
'init=False requires a real default':'''@dataclass
class Bad(Node):
    value: int=field(init=False)
def run() -> int:
    value=Bad()
    return 42
''',
'field option requires literal boolean':'''@dataclass
class Bad(Node):
    value: int=field(default=0,init=1)
def run() -> int:
    return 42
''',
'unverified init=False callback factory remains rejected':'''def callback() -> int:
    return 42
@dataclass
class Bad(Node):
    value: int=field(default_factory=callback,init=False)
def run() -> int:
    return 42
''',
'shadowed enumerate cannot prove a text element':'''def build(chunks: list[str],enumerate) -> TemplateLiteral:
    parts: list[str | Node]=[]
    for index,chunk in enumerate(chunks):
        parts.append(chunk)
    return TemplateLiteral(parts=parts)
def run() -> int:
    return 42
''',
}
if __name__=='__main__':sys.exit(run_cases(base=BASE,score='',cases=CASES,reject=REJECT))
