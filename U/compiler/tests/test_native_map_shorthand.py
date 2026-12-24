"""Actual shorthand builder, production AST metadata and invalid inputs.

A strict typed component audit, not the complete native parser. Selection keeps
the real method body and selected real dataclass declarations without edits.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_ast_text_parts import main as run_cases
nodes=ast.parse((ROOT/'u2c/ast_nodes.py').read_text());parser=ast.parse((ROOT/'u2c/parser.py').read_text())
cls=next(n for n in parser.body if isinstance(n,ast.ClassDef) and n.name=='Parser')
method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='_make_shorthand_map')
BASE='from dataclasses import dataclass,field\nfrom typing import List,Optional\nfrom copy import deepcopy as py_model_deepcopy\n'+'\n'.join(ast.unparse(n) for n in nodes.body if isinstance(n,ast.ClassDef) and n.name in {'Node','Identifier','MapLiteral','Block','Literal'})+'\nclass Parser:\n'+'\n'.join('    '+line for line in ast.unparse(method).splitlines())+'\n'
CASES={
'actual builder empty metadata and location':'''def run() -> int:
    pairs: list[tuple[Node | None,Node | None]]=[]
    result=Parser()._make_shorthand_map(pairs,40,2)
    if result is None:
        return 0
    return result.line+result.col if result.from_shorthand and not result.is_set and len(result.pairs)==0 and len(result.elements)==0 else 0
''',
'actual builder retains key aliases and independent values':'''def run() -> int:
    key=Identifier(line=40,col=2,name='alpha')
    pairs: list[tuple[Node | None,Node | None]]=[(key,None),(key,None)]
    result=Parser()._make_shorthand_map(pairs,1,1)
    if result is None:
        return 0
    aa,bb=result.pairs[0]
    cc,dd=result.pairs[1]
    first=result.elements[0]
    if aa is None:
        return 0
    if cc is None:
        return 0
    if first is None:
        return 0
    if isinstance(bb,Identifier):
        if isinstance(dd,Identifier):
            return 42 if id(aa)==id(key) and id(cc)==id(key) and id(first)==id(key) and id(bb)!=id(key) and id(dd)!=id(bb) and bb.name=='alpha' and bb.line==40 and bb.col==2 else 0
    return 0
''',
'actual builder preserves Unicode names':'''def run() -> int:
    key=Identifier(line=42,name='é😀')
    pairs: list[tuple[Node | None,Node | None]]=[(key,None)]
    result=Parser()._make_shorthand_map(pairs,0,0)
    if result is None:
        return 0
    aa,bb=result.pairs[0]
    if isinstance(bb,Identifier):
        return bb.line if bb.name==key.name else 0
    return 0
''',
'actual builder value snapshots survive key mutation':'''def run() -> int:
    key=Identifier(line=40,col=2,name='first')
    pairs: list[tuple[Node | None,Node | None]]=[(key,None)]
    result=Parser()._make_shorthand_map(pairs,0,0)
    if result is None:
        return 0
    key.name='second'
    key.line=1
    if result is None:
        return 0
    aa,bb=result.pairs[0]
    if isinstance(bb,Identifier):
        return bb.line+bb.col if bb.name=='first' else 0
    return 0
''',
'actual builder metadata clone shares cloned key memo':'''def run() -> int:
    key=Identifier(line=42,name='alpha')
    pairs: list[tuple[Node | None,Node | None]]=[(key,None)]
    original=Parser()._make_shorthand_map(pairs,0,0)
    if original is None:
        return 0
    copied=py_model_deepcopy(original)
    aa,bb=copied.pairs[0]
    first=copied.elements[0]
    if aa is None:
        return 0
    if bb is None:
        return 0
    if isinstance(first,Identifier):
        return first.line if copied.from_shorthand and id(aa)==id(first) and id(first)!=id(key) and id(bb)!=id(first) else 0
    return 0
''',
'production map metadata defaults have fresh storage':'''def run() -> int:
    first=MapLiteral()
    second=MapLiteral()
    first.elements.append(Identifier())
    return 42 if not first.from_shorthand and not second.from_shorthand and len(second.elements)==0 and len(second.pairs)==0 else 0
''',
'production map metadata cycles retain clone identity':'''def run() -> int:
    value=MapLiteral(from_shorthand=True)
    value.elements.append(value)
    copied=py_model_deepcopy(value)
    child=copied.elements[0]
    if child is None:
        return 0
    return 42 if copied.from_shorthand and id(child)==id(copied) and id(copied)!=id(value) else 0
''',

'actual builder rejects invalid keys without a partial map':'''def run() -> int:
    pairs: list[tuple[Node | None,Node | None]]=[(Identifier(),None),(None,None)]
    result=Parser()._make_shorthand_map(pairs,0,0)
    return 42 if result is None else 0
''',
'actual builder bulk ordered keys':'''def run() -> int:
    pairs: list[tuple[Node | None,Node | None]]=[]
    for pos in range(42):
        pairs.append((Identifier(line=pos,name='key'),None))
    result=Parser()._make_shorthand_map(pairs,0,0)
    if result is None:
        return 0
    return len(result.elements) if len(result.pairs)==42 else 0
''',
}
CASES['actual builder rejects a base node with identifier kind']='''def run() -> int:
    key=Node(kind='Identifier')
    pairs: list[tuple[Node | None,Node | None]]=[(key,None)]
    result=Parser()._make_shorthand_map(pairs,0,0)
    return 42 if result is None else 0
'''
REJECT={
'metadata rejects non-node elements':'''def run() -> int:
    value=MapLiteral(elements=['bad'])
    return 42
''',
'metadata preserves mutable list invariance':'''def run() -> int:
    children: list[Identifier]=[Identifier()]
    value=MapLiteral(elements=children)
    return 42
''',
'actual builder rejects mismatched pair components':'''def run() -> int:
    pairs: list[tuple[str,Node | None]]=[('bad',None)]
    result=Parser()._make_shorthand_map(pairs,0,0)
    return 42
''',
}
if __name__=='__main__':sys.exit(run_cases(base=BASE,score='',cases=CASES,reject=REJECT))
