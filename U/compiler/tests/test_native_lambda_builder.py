"""Actual production lambda-name appender, scalar Token, complete ModType.

Strict typed component only, not a complete native lambda parser or lexer.
Actual production declarations and method body are mechanically retained.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_ast_text_parts import main as run_cases
from test_native_lambda_params import BASE as NODES, SCORE
from test_native_token_literals import TOKEN
tree=ast.parse((ROOT/'u2c/parser.py').read_text())
parser=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Parser')
methods=[n for n in parser.body if isinstance(n,ast.FunctionDef) and n.name in {'_append_lambda_parameter','_make_paren_block'}]
BUILDER='class Parser:\n'+'\n'.join('    '+s for method in methods for s in ast.unparse(method).splitlines())+'\n'
BASE=NODES+'\n'+TOKEN+'\n'+BUILDER
CASES={
'actual untyped parameter preserves scalar token name':'''def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    token=Token('IDENT','é😀',1,2)
    valid=parser._append_lambda_parameter(params,token.value)
    return 42 if valid and total(Lambda(params=params))==2 else 0
''',
'actual typed parameter preserves ModType alias':'''def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    token=Token('IDENT','named',1,2)
    typ=ModType('U',['+R'])
    valid=parser._append_lambda_parameter(params,token.value,typ)
    if valid:
        value=params[0]
        if isinstance(value,tuple):
            name,other=value
            other.mods.append('+M')
            return 42 if name=='named' and id(other)==id(typ) and repr(typ)=='U32+M+R' else 0
    return 0
''',
'mixed actual names and destructure retain parameter order':'''def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    typ=ModType('I')
    first=Token('IDENT','a',1,2)
    second=Token('IDENT','name',1,2)
    aa=parser._append_lambda_parameter(params,first.value)
    bb=parser._append_lambda_parameter(params,second.value,typ)
    pattern=ListDestructure(names=['x','y'])
    params.append(pattern)
    return total(Lambda(params=params))+34 if aa and bb else 0
''',
'invalid scalar names return False without partial append':'''def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=['kept']
    typ=ModType('I')
    parser=Parser()
    aa=parser._append_lambda_parameter(params,None)
    bb=parser._append_lambda_parameter(params,True,typ)
    cc=parser._append_lambda_parameter(params,42)
    dd=parser._append_lambda_parameter(params,1.5,typ)
    return 42 if not aa and not bb and not cc and not dd and total(Lambda(params=params))==4 else 0
''',
'captured name and tuple survive Token replacement':'''def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    typ=ModType('I')
    token=Token('IDENT','before',1,2)
    name=token.value
    token.value=42
    valid=parser._append_lambda_parameter(params,name,typ)
    return 42 if valid and total(Lambda(params=params))==7 else 0
''',
'mutable list aliases observe actual builder append':'''def identity(params: list[str | tuple[str,ModType] | ListDestructure]) -> list[str | tuple[str,ModType] | ListDestructure]:
    return params
def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    alias=identity(params)
    valid=parser._append_lambda_parameter(alias,'abc')
    return 42 if valid and total(Lambda(params=params))==3 else 0
''',
'empty name and empty ModType preserve actual tuple tag':'''def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    typ=ModType()
    valid=parser._append_lambda_parameter(params,'',typ)
    value=params[0]
    return 42 if valid and isinstance(value,tuple) and amount(value)==0 else 0
''',
'failed builder leaves earlier typed tuple alias intact':'''def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    typ=ModType('I')
    first=parser._append_lambda_parameter(params,'x',typ)
    second=parser._append_lambda_parameter(params,-18446744073709551617,typ)
    item=params[0]
    if isinstance(item,tuple):
        name,other=item
        return 42 if first and not second and len(params)==1 and name=='x' and id(other)==id(typ) else 0
    return 0
''',
'builder called during declared list initialization remains ordered':'''def build(name: str | int | float | bool | None, typ: ModType) -> Lambda:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    accepted=parser._append_lambda_parameter(params,name,typ)
    return Lambda(params=params)
def run() -> int:
    parser=Parser()
    typ=ModType('I')
    event=build('abc',typ)
    return total(event)+38
''',
}
CASES.update({
'initialized instance token annotation retains indexed scalar value':'''class Reader:
    def __init__(self,tokens: list[Token]):
        self.tokens: list[Token]=tokens
    def value(self) -> str | int | float | bool | None:
        return self.tokens[0].value
def run() -> int:
    token=Token('IDENT','abc',1,2)
    tokens: list[Token]=[token]
    reader=Reader(tokens)
    name=reader.value()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    parser=Parser()
    accepted=parser._append_lambda_parameter(params,name)
    return total(Lambda(params=params))+39 if accepted else 0
''',
'guarded scalar text reboxes into nullable string node sum':'''def lift(name: str | int | float | bool | None) -> str | Node | None:
    if isinstance(name,str):
        return name
    return None
def run() -> int:
    token=Token('IDENT','é😀',1,2)
    value=lift(token.value)
    if isinstance(value,str):
        return len(value)+40
    return 0
''',
'nullable peer early-return guard retains actual tuple object':'''def append(params: list[str | tuple[str,ModType] | ListDestructure],typ: ModType | None) -> bool:
    if typ is None:
        return False
    params.append(('name',typ))
    return True
def run() -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    typ=ModType('I')
    accepted=append(params,typ)
    return total(Lambda(params=params))+37 if accepted else 0
''',
'actual block builder copies sequence and retains child aliases':'''def run() -> int:
    parser=Parser()
    first=Identifier(line=20)
    second=Identifier(line=22)
    rest: list[Node | None]=[second]
    block=parser._make_paren_block(first,rest,7,9)
    rest[0]=None
    aa=block.body[0]
    bb=block.body[1]
    if aa is None:
        return 0
    if bb is None:
        return 0
    return aa.line+bb.line if block.line==7 and block.col==9 and id(aa)==id(first) and id(bb)==id(second) else 0
''',
'actual block builder preserves null children and input sequence':'''def run() -> int:
    parser=Parser()
    child=Identifier(line=42)
    rest: list[Node | None]=[None,child]
    block=parser._make_paren_block(None,rest,7,9)
    item=block.body[2]
    if item is None:
        return 0
    return 42 if len(block.body)==3 and block.body[0] is None and block.body[1] is None and id(item)==id(child) and len(rest)==2 else 0
''',
'actual block builder allocates independent bodies on repeated calls':'''def run() -> int:
    parser=Parser()
    child=Identifier(line=42)
    rest: list[Node | None]=[]
    first=parser._make_paren_block(child,rest,1,2)
    second=parser._make_paren_block(child,rest,3,4)
    first.body.append(None)
    return 42 if len(first.body)==2 and len(second.body)==1 and len(rest)==0 else 0
''',
})
REJECT={
'unguarded scalar cannot be reboxed as a lambda name':'''def run(name: str | int | float | bool | None) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    params.append(name)
    return 42
''',
'integer guard is not a string proof':'''def run(name: str | int | float | bool | None) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    if isinstance(name,int):
        params.append(name)
    return 42
''',
'ordinary string list cannot alias mutable parameter list':'''def run() -> int:
    params: list[str]=[]
    accepted=Parser()._append_lambda_parameter(params,'x')
    return 42
''',
'Token name list is not a scalar':'''def run() -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    accepted=Parser()._append_lambda_parameter(params,[])
    return 42
''',
'non-ModType argument is not a typed parameter':'''def run() -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    accepted=Parser()._append_lambda_parameter(params,'x',Identifier())
    return 42
''',
'list payload cannot enter scalar parameter name':'''def run(name: str | int | float | bool | list[Node | None] | None) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    accepted=Parser()._append_lambda_parameter(params,name)
    return 42
''',
'six-arm Literal raw text extraction remains unsupported':'''def run(name: str | int | float | bool | list[Node | None] | None) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    if isinstance(name,str):
        params.append(name)
    return 42
''',
'guarded scalar cannot switch to an integer-model sum':'''def run(name: str | int | float | bool | None) -> int:
    values: list[int | Node]=[]
    if isinstance(name,str):
        values.append(name)
    return 42
''',
'reassigned scalar loses string proof':'''def run(name: str | int | float | bool | None) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    if isinstance(name,str):
        name=42
        params.append(name)
    return 42
''',
'indexed scalar guard is not a stable local proof':'''def run(names: list[str | int | float | bool | None]) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    if isinstance(names[0],str):
        params.append(names[0])
    return 42
''',
'lambda peer clone remains an explicit rejection':'''def run() -> int:
    event=py_model_deepcopy(Lambda())
    return 42
''',
}
REJECT.update({
'unguarded nullable peer cannot enter tuple arm':'''def run(typ: ModType | None) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    params.append(('x',typ))
    return 42
''',
'peer write kills local non-null guard':'''def run(typ: ModType | None) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    if typ is not None:
        typ=None
        params.append(('x',typ))
    return 42
''',
'peer branch write kills outer non-null guard':'''def run(typ: ModType | None,flag: bool) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    if typ is not None:
        if flag:
            typ=None
        params.append(('x',typ))
    return 42
''',
'repeated peer field is not a stable local proof':'''class Holder:
    def __init__(self,typ: ModType | None):
        self.typ: ModType | None=typ
def run(holder: Holder) -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    if holder.typ is not None:
        params.append(('x',holder.typ))
    return 42
''',
'conflicting annotated initializer cannot hide wrong tuple peer':'''class Holder:
    def __init__(self):
        self.typ: ModType=42
def run() -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    holder=Holder()
    params.append(('x',holder.typ))
    return 42
''',
'conflicting later initializer write cannot hide wrong tuple peer':'''class Holder:
    def __init__(self,typ: ModType):
        self.typ: ModType=typ
        self.typ=42
def run() -> int:
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    typ=ModType('I')
    holder=Holder(typ)
    params.append(('x',holder.typ))
    return 42
''',
'subtype mutable body cannot be widened by block construction':'''def run(rest: list[Identifier]) -> int:
    parser=Parser()
    value=parser._make_paren_block(None,rest,1,2)
    return 42
''',
'body rejects a primitive child':'''def run() -> int:
    parser=Parser()
    rest: list[Node | None]=[]
    value=parser._make_paren_block(42,rest,1,2)
    return 42
''',
})
if __name__=='__main__':sys.exit(run_cases(base=BASE,score=SCORE,cases=CASES,reject=REJECT))
