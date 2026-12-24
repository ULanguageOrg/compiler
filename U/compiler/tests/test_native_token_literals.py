"""Actual full Token class and selected production literal constructors.

Strict typed component tests, not a complete native tokenizer/parser claim.
The whole Token class (including both methods) and the actual two Parser method
bodies are retained. Failures, unsupported protocols and domain limits are
reported separately from successful parses.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_ast_text_parts import main as run_cases
nodes=ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
tokens=ast.parse((ROOT/'u2c/tokenizer.py').read_text())
parser=ast.parse((ROOT/'u2c/parser.py').read_text())
cls=next(n for n in parser.body if isinstance(n,ast.ClassDef) and n.name=='Parser')
methods=[n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name in {'_token_literal','_plain_token_literal'}]
TOKEN=ast.unparse(next(n for n in tokens.body if isinstance(n,ast.ClassDef) and n.name=='Token'))+'\n'
BASE='from dataclasses import dataclass,field\nfrom copy import deepcopy as py_model_deepcopy\n'+'\n'.join(ast.unparse(n) for n in nodes.body if isinstance(n,ast.ClassDef) and n.name in {'Node','Literal','Block'})+'\n'+TOKEN+'\nclass Parser:\n'+'\n'.join('    '+line for method in methods for line in ast.unparse(method).splitlines())+'\n'
CASES={
'actual Token wide integer and full repr':'''def run() -> int:
    token=Token('INT',1267650600228229401496703205377,7,9)
    value=Parser()._token_literal(token,'int')
    local=value.value
    if isinstance(local,int):
        return 42 if str(local)=='1267650600228229401496703205377' and value.line==7 and value.col==0 and token.__repr__()=='INT(1267650600228229401496703205377)@7:9' else 0
    return 0
''',
'actual Token negative wide value and guarded roundtrip':'''def run() -> int:
    token=Token('INT',-18446744073709551617,7,9)
    value=Parser()._token_literal(token,'int')
    local=value.value
    if isinstance(local,int):
        again=Token('INT',local,7,9)
        return 42 if again.__repr__()=='INT(-18446744073709551617)@7:9' else 0
    return 0
''',
'actual ASCII constructor preserves NUL sentinel and column':'''def run() -> int:
    token=Token('ASTR','a\\x00\\x01z',7,9)
    value=Parser()._token_literal(token,'S',True,True)
    local=value.value
    if isinstance(local,str):
        return 42 if len(local)==4 and repr(local)=="'a\\\\x00\\\\x01z'" and value.ascii and value.line==7 and value.col==9 else 0
    return 0
''',
'actual plain string fast path preserves Unicode and NUL':'''def run() -> int:
    token=Token('STR','é\\x00😀',7,9)
    value=Parser()._plain_token_literal(token)
    if value is None:
        return 0
    local=value.value
    if isinstance(local,str):
        return 42 if len(local)==3 and repr(local)=="'é\\\\x00😀'" and value.col==9 else 0
    return 0
''',
'actual eligibility keeps braced strings on original path':'''def run() -> int:
    first=Token('STR','{{name}}',7,9)
    second=Token('STR','é\\x00{name}',7,9)
    aa=Parser()._plain_token_literal(first)
    bb=Parser()._plain_token_literal(second)
    return 42 if aa is None and bb is None else 0
''',
'actual eligibility does not turn nontext into a string':'''def run() -> int:
    token=Token('INT',42,7,9)
    result=Parser()._plain_token_literal(token)
    return 42 if result is None and token.text_value()=='' else 0
''',
'five tags retain bool versus int and null':'''def run() -> int:
    aa=Token('KW',True,1,2)
    bb=Token('INT',1,1,2)
    cc=Token('KW',False,1,2)
    dd=Token('EOF',None,1,2)
    ee=Token('FLOAT',1.0,1,2)
    good=aa.__repr__()=='KW(True)@1:2' and bb.__repr__()=='INT(1)@1:2' and cc.__repr__()=='KW(False)@1:2' and dd.__repr__()=='EOF(None)@1:2' and ee.__repr__()=='FLOAT(1.0)@1:2'
    value=Parser()._token_literal(aa,'L')
    local=value.value
    return 42 if good and isinstance(local,bool) else 0
''',
'actual full Token text getter decodes sentinel once':'''def run() -> int:
    aa=Token('IDENT','é😀\\x01s',1,2)
    bb=Token('EOF',None,1,2)
    return 42 if aa.text_value()=='é😀\\x01s' and bb.text_value()=='' else 0
''',
'actual Token repr retains negative zero':'''def run() -> int:
    token=Token('FLOAT',-0.0,1,2)
    value=Parser()._token_literal(token,'float')
    local=value.value
    if isinstance(local,float):
        return 42 if local==0.0 and token.__repr__()=='FLOAT(-0.0)@1:2' else 0
    return 0
''',
'local snapshot and literal survive token mutation':'''def run() -> int:
    token=Token('INT',1267650600228229401496703205377,1,2)
    before=token.value
    literal=Parser()._token_literal(token,'int')
    token.value=False
    after=literal.value
    if isinstance(before,int):
        if isinstance(after,int):
            return 42 if str(before)==str(after) and token.__repr__()=='INT(False)@1:2' else 0
    return 0
''',
'clone retains independent literal carrier':'''def run() -> int:
    token=Token('STR','é\\x00😀',1,2)
    original=Parser()._token_literal(token,'S')
    copied=py_model_deepcopy(original)
    original.value=41
    local=copied.value
    if isinstance(local,str):
        return 42 if len(local)==3 and token.__repr__()=="STR('é\\\\x00😀')@1:2" else 0
    return 0
''',
'five scalar substring uses decoded text':'''def contains(value: str | int | float | bool | None) -> bool:
    if isinstance(value,str):
        return '\\x00' in value and 'z' not in value and '😀' in value and '' in value
    return False
def run() -> int:
    token=Token('STR','é\\x00😀',1,2)
    return 42 if contains(token.value) else 0
''',
'five scalar truth observes payload not carrier presence':'''def truth(value: str | int | float | bool | None) -> bool:
    return bool(value)
def run() -> int:
    aa=Token('INT',0,1,2)
    bb=Token('STR','',1,2)
    cc=Token('FLOAT',-0.0,1,2)
    dd=Token('KW',False,1,2)
    ee=Token('EOF',None,1,2)
    ff=Token('STR','\\x00',1,2)
    return 42 if not truth(aa.value) and not truth(bb.value) and not truth(cc.value) and not truth(dd.value) and not truth(ee.value) and truth(ff.value) else 0
''',
'boxed parameters and resolved Token calls stay typed':'''def build(value: int) -> Token:
    return Token('INT',value,1,2)
def use(token: Token) -> int:
    local=token.value
    if isinstance(local,int):
        return 42 if str(local)=='42' else 0
    return 0
def run() -> int:
    token=build(42)
    return use(token)
''',
'null comparison and object identity use no dataclass equality':'''def run() -> int:
    token=Token('INT',42,1,2)
    other=token
    return 42 if token is not None and id(token)==id(other) and bool(token) else 0
''',
}
REJECT={
'fake list arm cannot enter Token scalar storage':'''def run() -> int:
    token=Token('BAD',[],1,2)
    return 42
''',
'unproved literal list can not narrow into scalar':'''def run(value: str | int | float | bool | list[Node | None] | None) -> int:
    token=Token('BAD',value,1,2)
    return 42
''',
'unsupported integer radix is still explicit':'''def run(text: str) -> int:
    token=Token('INT',int(text,8),1,2)
    return 42
''',
'dataclass equality needs its real protocol':'''def run() -> int:
    first=Token('INT',42,1,2)
    second=Token('INT',42,1,2)
    return 42 if first==second else 0
''',
'implicit dataclass hash is unverified':'''def run() -> int:
    token=Token('INT',42,1,2)
    return hash(token)
''',
'raw class repr does not bypass explicit method lowering':'''def run() -> int:
    token=Token('INT',42,1,2)
    value=repr(token)
    return 42
''',
'container equality observes dataclass values':'''def run() -> int:
    first: list[Token]=[Token('INT',42,1,2)]
    second: list[Token]=[Token('INT',42,1,2)]
    return 42 if first==second else 0
''',
'unknown call cannot retain a transport reference':'''def run() -> int:
    token=Token('INT',42,1,2)
    unknown(token)
    return 42
''',
'nontransport parameter cannot hide Token equality':'''def compare(aa: object,bb: object) -> bool:
    return aa==bb
def run() -> int:
    token=Token('INT',42,1,2)
    return 42 if compare(token,token) else 0
''',
'wrapper equality cannot hide Token fields':'''class Box:
    def __init__(self,value: Token):
        self.value=value
def run() -> int:
    aa=Box(Token('INT',42,1,2))
    bb=Box(Token('INT',42,1,2))
    return 42 if aa==bb else 0
''',
'wrapper truth protocol cannot be ignored':'''class Box:
    def __init__(self,value: Token):
        self.value=value
    def __bool__(self) -> bool:
        return False
def run() -> int:
    aa=Box(Token('INT',42,1,2))
    return 42 if aa else 0
''',
'constructor aliases require a class-value model':'''def run() -> int:
    maker=Token
    value=maker('INT',42,1,2)
    return 42
''',
'closure capture cannot hide Token equality':'''def run() -> int:
    token=Token('INT',42,1,2)
    def same() -> bool:
        return token==token
    return 42 if same() else 0
''',
'global storage cannot leak class protocols':'''token=Token('INT',42,1,2)
def run() -> int:
    return 42
''',
'Token reflection needs a separate object model':'''def run() -> int:
    token=Token('INT',42,1,2)
    value=getattr(token,'value')
    return 42
''',
'unresolved append cannot hide a reference':'''def retain(items: object, value: Token) -> int:
    items.append(value)
    return 42
def run() -> int:
    token=Token('INT',42,1,2)
    return retain([],token)
''',
'container truth cannot use class non-null truth':'''def run() -> int:
    values: list[Token]=[]
    return 42 if bool(values) else 0
''',
'resolved method parameter cannot erase transport type':'''class Box:
    def observe(self,value: object) -> bool:
        return value==value
def run() -> int:
    token=Token('INT',42,1,2)
    return 42 if Box().observe(token) else 0
''',
'return annotation cannot erase transport type':'''def erase(token: Token) -> object:
    return token
def run() -> int:
    token=Token('INT',42,1,2)
    value=erase(token)
    return 42
''',
'custom class equality cannot be dropped':'''@dataclass
class Record:
    value: str | int | float | bool | None
    def __eq__(self,other: object) -> bool:
        return True
def run() -> int:
    return 42
''',
'surrogate scalar text has no valid Unicode wire':'''def run() -> int:
    token=Token('STR','\\ud800',1,2)
    return 42
''',
}
CASES['actual Token integer construction parses exact hexadecimal text']="""def make(text: str) -> Token:
    return Token('INT',int(text,base=16),1,2)
def run() -> int:
    token=make('-0x10000000000000000000000001')
    return 42 if token.__repr__()=='INT(-1267650600228229401496703205377)@1:2' else 0
"""
CASES['constant text equality and membership inspect every actual scalar tag']="""def accepts(token: Token) -> bool:
    return token.value=='@' or token.value in ('é😀','x')
def run() -> int:
    aa=Token('OP','@',1,2)
    bb=Token('IDENT','é😀',1,2)
    cc=Token('INT',42,1,2)
    dd=Token('EOF',None,1,2)
    ee=Token('FLOAT',42.0,1,2)
    ff=Token('KW',True,1,2)
    return 42 if accepts(aa) and accepts(bb) and not accepts(cc) and not accepts(dd) and not accepts(ee) and not accepts(ff) and '@'==aa.value and cc.value not in ('@','x') else 0
"""
CASES['effectful scalar subject runs once in a text membership test']="""class Reader:
    def __init__(self):
        self.calls: int=0
    def read(self) -> str | int | float | bool | None:
        self.calls=self.calls+1
        return '@'
def run() -> int:
    reader=Reader()
    accepted=reader.read() in ('@','x')
    return 42 if accepted and reader.calls==1 else 0
"""
if __name__=='__main__':sys.exit(run_cases(base=BASE,score='',cases=CASES,reject=REJECT))
