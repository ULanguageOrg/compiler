"""Actual export construction and conditional model collection contexts.

Retains complete production Parser initializer and selected method bodies.
Native component checks do not establish full native parser coverage.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_ast_text_parts import main as run_cases
from test_native_token_literals import TOKEN
nodes=ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
parser=next(n for n in ast.parse((ROOT/'u2c/parser.py').read_text()).body if isinstance(n,ast.ClassDef) and n.name=='Parser')
methods=[n for n in parser.body if isinstance(n,ast.FunctionDef) and n.name in {'__init__','_make_export_block','_reject_annotations'}]
BASE='from dataclasses import dataclass,field\nfrom typing import List,Optional\n'+'\n'.join(ast.unparse(n) for n in nodes.body if isinstance(n,ast.ClassDef) and n.name in {'Node','Block','Export','Identifier','ExprStmt','Literal'})+'\n'+TOKEN+'\nclass Parser:\n'+'\n'.join('    '+line for method in methods for line in ast.unparse(method).splitlines())+'\n'
CASES={
'actual export preserves body and child aliases':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    child=Identifier(line=42)
    body: list[Node | None]=[child]
    event=parser._make_export_block('module',body,7,9)
    body.append(None)
    values=event.body
    if values is None:
        return 0
    first=values[0]
    if first is None:
        return 0
    return 42 if id(first)==id(child) and len(values)==2 and event.line==7 and event.col==9 and event.name=='module' and event.decl is None else 0
''',
'actual export fresh default items on repeated calls':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    body: list[Node | None]=[]
    aa=parser._make_export_block('a',body,1,2)
    bb=parser._make_export_block('b',body,1,2)
    aa.items.append('name')
    return 42 if len(aa.items)==1 and len(bb.items)==0 else 0
''',
'conditional annotated model lists retain both branches':'''def build(empty: bool,child: Node) -> Export:
    body: list[Node | None]=[] if empty else [child]
    return Export(body=body)
def run() -> int:
    child=Identifier(line=42)
    aa=build(True,child)
    bb=build(False,child)
    a=aa.body
    b=bb.body
    if a is None:
        return 0
    if b is None:
        return 0
    first=b[0]
    if first is None:
        return 0
    return 42 if len(a)==0 and len(b)==1 and id(first)==id(child) else 0
''',
'conditional constructor argument retains supplied list alias':'''def build(empty: bool,body: list[Node | None]) -> Export:
    return Export(body=[] if empty else body)
def run() -> int:
    child=Identifier(line=42)
    body: list[Node | None]=[child]
    aa=build(True,body)
    bb=build(False,body)
    body.append(None)
    a=aa.body
    b=bb.body
    if a is None:
        return 0
    if b is None:
        return 0
    return 42 if len(a)==0 and len(b)==2 else 0
''',
'conditional return preserves contextual list shape':'''def build(empty: bool,body: list[Node | None]) -> list[Node | None]:
    return [] if empty else body
def run() -> int:
    child=Identifier(line=42)
    body: list[Node | None]=[child]
    aa=build(True,body)
    bb=build(False,body)
    first=bb[0]
    if first is None:
        return 0
    return 42 if len(aa)==0 and len(bb)==1 and id(first)==id(child) else 0
''',
'actual annotation checker handles null empty and ordinary nodes':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    members: list[Node | None]=[None]
    child=Identifier(name='plain')
    members.append(child)
    parser._reject_annotations(None,'User')
    parser._reject_annotations([],'User')
    parser._reject_annotations(members,'User')
    return 42 if len(parser.errors)==0 else 0
''',
'actual checker continues past ordinary literal before annotation':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    ordinary=Literal(value=42)
    bad=Literal(value='@')
    aa=ExprStmt(line=3,expr=ordinary)
    bb=ExprStmt(line=7,expr=bad)
    members: list[Node | None]=[aa,bb]
    parser._reject_annotations(members,'User')
    return 42 if len(parser.errors)==1 and parser.errors[0].startswith('Line 7:') else 0
''',
'actual checker requires Literal subtype not forged kind':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    child=Identifier(kind='Literal',name='@')
    statement=ExprStmt(expr=child)
    members: list[Node | None]=[statement]
    parser._reject_annotations(members,'User')
    return 42 if len(parser.errors)==0 else 0
''',
}
REJECT={
'conditional unused branch is still validated':'''def run() -> int:
    body: list[Node | None]=[] if True else [42]
    return 42
''',
'conditional constructor rejects primitive child':'''def run() -> int:
    event=Export(body=[] if True else ['wrong'])
    return 42
''',
'conditional unknown branch cannot prove model list':'''def build(flag: bool) -> list[Node | None]:
    return [] if flag else unknown()
def run() -> int:
    return 42
''',
'mutable subtype collection cannot be widened':'''def build(flag: bool,body: list[Identifier]) -> Export:
    return Export(body=[] if flag else body)
def run() -> int:
    return 42
''',
'null branch is not an empty nonnullable list':'''def build(flag: bool) -> list[Node | None]:
    return [] if flag else None
def run() -> int:
    return 42
''',
'annotation checker rejects primitive members':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    parser._reject_annotations([42],'User')
    return 42
''',
}
REJECT['nullable source iteration still requires presence proof']='''
def run(members: list[Node | None] | None) -> int:
    for item in members:
        if item is not None:
            return item.line
    return 42
'''
REJECT['conditional nested invalid arm cannot hide behind two conditions']='''
def run() -> int:
    body: list[Node | None]=[] if True else ([] if False else [42])
    return 42
'''

if __name__=='__main__':sys.exit(run_cases(base=BASE,score='',cases=CASES,reject=REJECT))
