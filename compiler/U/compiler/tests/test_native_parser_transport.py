"""Lossless parser-boundary primitives and immutable indexed text, strict native.

Actual Token and literal-builder declarations are retained. This is component
coverage; complete tokenizer execution has its separate audit.
"""
import pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_native_token_literals import BASE
from test_native_ast_text_parts import main as run_cases
CASES={
'ordinary scalar dataclass fields retain their primitive types':'''@dataclass
class Chunk:
    text: str
    is_expression: bool
    is_raw: bool
def run() -> int:
    first=Chunk('é😀',True,False)
    values: list[Chunk]=[]
    values.append(first)
    total=40
    for chunk in values:
        if chunk.is_expression and not chunk.is_raw:
            total+=len(chunk.text)
    return total
''',
'nullable disjunction and conjunction short circuit in Python order':'''def empty(values: list[str] | None) -> bool:
    return values is None or len(values)==0
def inspect(token: Token | None) -> bool:
    return token is not None and token.kind=='STR' and token.value=='kept'
def run() -> int:
    token=Token('STR','kept',1,2)
    return 42 if empty(None) and empty([]) and not empty(['kept']) and inspect(token) and not inspect(None) else 0
''',
'scalar str conversion covers all five logical tags':'''def stringify(token: Token) -> str:
    value=token.value
    return str(value)
def run() -> int:
    aa=Token('STR','é😀',1,2)
    bb=Token('INT',1267650600228229401496703205376,1,2)
    cc=Token('FLOAT',-0.0,1,2)
    dd=Token('KW',True,1,2)
    ee=Token('EOF',None,1,2)
    return 42 if stringify(aa)=='é😀' and stringify(bb)=='1267650600228229401496703205376' and stringify(cc)=='-0.0' and stringify(dd)=='True' and stringify(ee)=='None' else 0
''',
'verified primitive field slots can accompany a pure constructor':'''def run() -> int:
    original=Token('IDENT','kept',20,22)
    copied=Token(original.kind,'again',original.line,original.col)
    return 42 if copied.kind=='IDENT' and copied.line+copied.col==42 else 0
''',
'single-binding nullable model guard survives a continue in its loop':'''def choose(flag: bool,child: Node) -> Node | None:
    return child if flag else None
def run() -> int:
    child=Literal(line=42)
    parts: list[str | Node]=[]
    for index in range(2):
        candidate=choose(index==1,child)
        if candidate is None:
            continue
        parts.append(candidate)
    last=parts[0]
    if isinstance(last,str):
        return 0
    return last.line if len(parts)==1 else 0
''',
'codepoint buffer preserves NUL sentinel and every UTF-8 width':r'''def run() -> int:
    codes: list[int]=[0,1,127,128,2047,2048,65535,65536,1114111]
    token=Token('STR',''.join(chr(code) for code in codes),1,2)
    value=token.value
    if isinstance(value,str):
        return 42 if len(value)==9 and value=='\x00\x01\x7f\x80\u07ff\u0800\uffff\U00010000\U0010ffff' else 0
    return 0
''',
'empty codepoint buffer stays a string not null':'''def run() -> int:
    codes: list[int]=[]
    token=Token('STR',''.join(chr(code) for code in codes),1,2)
    return 42 if token.value=='' and token.value is not None else 0
''',
'codepoint temporary cannot shadow its source list':r'''def run() -> int:
    _u_codepoints_1: list[int]=[65,0,66]
    token=Token('STR',''.join(chr(code) for code in _u_codepoints_1),1,2)
    return 42 if token.value=='A\x00B' else 0
''',
'Unicode decimal float conversion keeps binary64 value':'''def run() -> int:
    token=Token('FLOAT',float('  -١٢_٣.٤e+٢  '),1,2)
    return 42 if token.__repr__()=='FLOAT(-12340.0)@1:2' else 0
''',
'negative zero float conversion keeps its sign':'''def run() -> int:
    token=Token('FLOAT',float('-٠.٠'),1,2)
    return 42 if token.__repr__()=='FLOAT(-0.0)@1:2' else 0
''',
'nullable text equality uses logical null and string tags':'''def equal(token: Token,other: str | None) -> bool:
    return token.value==other
def run() -> int:
    aa=Token('OP','é😀',1,2)
    bb=Token('EOF',None,1,2)
    cc=Token('INT',42,1,2)
    return 42 if equal(aa,'é😀') and equal(bb,None) and not equal(aa,None) and not equal(bb,'') and not equal(cc,'42') else 0
''',
'indexed Unicode text handles negative positions and empty slices':'''def inspect(text: str) -> int:
    total=0
    for index in range(len(text)):
        first=text[index]
        other=text[index:index+1]
        if first==other:
            total+=1
    tail=text[-1]
    empty=text[5:3]
    beginning=text[-3]
    return 42 if total==3 and tail=='x' and empty=='' and beginning=='é' else 0
def run() -> int:
    return inspect('é😀x')
''',
'rebinding text parameter cannot reuse an earlier index':'''def inspect(text: str) -> int:
    total=0
    for index in range(len(text)):
        first=text[index]
        other=text[index:index+1]
        if first==other:
            total+=1
    tail=text[-1]
    beginning=text[-3]
    text='kept'
    return 42 if total==3 and tail=='x' and beginning=='é' and text[0]=='k' else 0
def run() -> int:
    return inspect('é😀x')
''',
'constant global token kind can accompany one effectful payload':'''TOKEN_KIND='INT'
def payload() -> str:
    return '42'
def run() -> int:
    token=Token(TOKEN_KIND,int(payload()),1,2)
    return 42 if token.__repr__()=='INT(42)@1:2' else 0
''',
'break guard proves a captured scalar string inside the loop':'''def inspect(token: Token) -> int:
    total=0
    while True:
        value=token.value
        if not isinstance(value,str):
            break
        if value in {'kept':42}:
            total=42
        break
    return total
def run() -> int:
    token=Token('IDENT','kept',1,2)
    return inspect(token)
''',
}
REJECT={
'scalar dataclass equality still requires its Python protocol':'''@dataclass
class Chunk:
    text: str
def run() -> int:
    aa=Chunk('kept')
    bb=Chunk('kept')
    return 42 if aa==bb else 0
''',
'rebound nullable model does not retain an earlier nonnull proof':'''def run() -> int:
    child=Literal(line=42)
    candidate: Node | None=child
    parts: list[str | Node]=[]
    if candidate is None:
        return 0
    candidate=None
    parts.append(candidate)
    return 42
''',
'effectful payload cannot reorder a primitive field snapshot':'''def payload(token: Token) -> str:
    token.line=3
    return 'changed'
def run() -> int:
    original=Token('IDENT','kept',20,22)
    copied=Token(original.kind,payload(original),original.line,original.col)
    return 42
''',
'effectful comparison cannot reorder a mutable global read':'''OPTION: str | None='kept'
OPTION='again'
def item() -> Token:
    return Token('STR','kept',1,2)
def run() -> int:
    return 42 if item().value==OPTION else 0
''',
'codepoint transport cannot be forged':'def run() -> int:\n    values: list[int]=[65]\n    text=values.py_codepoint_wire()\n    return 42\n',
'float transport cannot be forged':'def run() -> int:\n    token=Token("FLOAT","1".py_float_text(),1,2)\n    return 42\n',
'codepoint filter needs a separate evaluation proof':'''def run() -> int:
    values: list[int]=[65,66]
    token=Token('STR',''.join(chr(code) for code in values if code>65),1,2)
    return 42
''',
'codepoint source requires nonnullable integer list':'''def run(values: list[int] | None) -> int:
    token=Token('STR',''.join(chr(code) for code in values),1,2)
    return 42
''',
'codepoint source cannot be a string list':'''def run() -> int:
    values: list[str]=['65']
    token=Token('STR',''.join(chr(code) for code in values),1,2)
    return 42
''',
'unknown integer base remains rejected':'''def run(base: int) -> int:
    token=Token('INT',int('42',base),1,2)
    return 42
''',
'rebound global is not an immutable call argument':'''TOKEN_KIND='INT'
TOKEN_KIND='OTHER'
def payload() -> str:
    return '42'
def run() -> int:
    token=Token(TOKEN_KIND,int(payload()),1,2)
    return 42
''',
}
if __name__=='__main__':sys.exit(run_cases(base=BASE,score='',cases=CASES,reject=REJECT))
