"""Actual Parser._const_eval with production typed nodes and exact arithmetic.

This mechanically selects the method and complete int_text helper module; it
is a unit audit of the actual evaluator, not a complete native parser claim.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_ast_text_parts import main as run_cases
nodes=ast.parse((ROOT/'u2c/ast_nodes.py').read_text());parser=ast.parse((ROOT/'u2c/parser.py').read_text())
cls=next(n for n in parser.body if isinstance(n,ast.ClassDef) and n.name=='Parser')
method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='_const_eval')
BASE='from dataclasses import dataclass,field\n'+'\n'.join(ast.unparse(n) for n in nodes.body if isinstance(n,ast.ClassDef) and n.name in {'Node','Literal','Identifier','BinOp','Block'})+'\n'+(ROOT/'u2c/int_text.py').read_text()+'\nclass Parser:\n'+'\n'.join('    '+line for line in ast.unparse(method).splitlines())+'\n'
CASES={
'actual evaluator retains difference beyond 64 bits':'''def run() -> int:
    parser=Parser()
    aa=Literal(value=1267650600228229401496703205377)
    bb=Literal(value=1267650600228229401496703205376)
    result=parser._const_eval(BinOp(op='-',left=aa,right=bb))
    return 42 if result=='0x1' else 0
''',
'nested multiply add and negative result stay exact':'''def run() -> int:
    parser=Parser()
    aa=Literal(value=18446744073709551616)
    bb=Literal(value=18446744073709551616)
    product=BinOp(op='*',left=aa,right=bb)
    negative=BinOp(op='-',left=Literal(value=0),right=product)
    result=parser._const_eval(negative)
    return 42 if result=='-0x100000000000000000000000000000000' else 0
''',
'bool constants fold as Python integer subtypes':'''def run() -> int:
    parser=Parser()
    yes=Literal(value=True)
    no=Literal(value=False)
    result=parser._const_eval(BinOp(op='+',left=yes,right=no))
    return 42 if result=='0x1' else 0
''',
'float text list and null remain unfoldable':'''def run() -> int:
    parser=Parser()
    aa=parser._const_eval(Literal(value=1.0))
    bb=parser._const_eval(Literal(value='1'))
    cc=parser._const_eval(Literal(value=[]))
    dd=parser._const_eval(Literal())
    return 42 if aa is None and bb is None and cc is None and dd is None else 0
''',
'wrong kind does not impersonate a literal':'''def run() -> int:
    parser=Parser()
    value=Literal(kind='Identifier',value=42)
    result=parser._const_eval(value)
    return 42 if result is None else 0
''',
'base node kind cannot impersonate a literal class':'''def run() -> int:
    parser=Parser()
    value=Node(kind='Literal')
    result=parser._const_eval(value)
    return 42 if result is None else 0
''',
'suffix G can exceed U32 without narrowing':'''def run() -> int:
    parser=Parser()
    result=parser._const_eval(Identifier(name='64G'))
    return 42 if result=='0x1000000000' else 0
''',
'large suffix prefix has no bounded int temporary':'''def run() -> int:
    parser=Parser()
    result=parser._const_eval(Identifier(name='18446744073709551616K'))
    return 42 if result=='0x4000000000000000000' else 0
''',
'Unicode decimal suffix prefix uses actual Python parsing':'''def run() -> int:
    parser=Parser()
    result=parser._const_eval(Identifier(name='١٢K'))
    return 42 if result=='0x3000' else 0
''',
'zero suffix and cancellation stay canonical':'''def run() -> int:
    parser=Parser()
    zero=parser._const_eval(Identifier(name='0000M'))
    node=Literal(value=-1267650600228229401496703205376)
    result=parser._const_eval(BinOp(op='-',left=node,right=node))
    return 42 if zero=='0x0' and result=='0x0' else 0
''',
'unrecognized identifiers and operators stay unfoldable':'''def run() -> int:
    parser=Parser()
    aa=parser._const_eval(Identifier(name='size'))
    bb=parser._const_eval(Identifier(name='fooK'))
    left=Literal(value=4)
    right=Literal(value=2)
    cc=parser._const_eval(BinOp(op='/',left=left,right=right))
    return 42 if aa is None and bb is None and cc is None else 0
''',
'null root or recursive child stays unfoldable':'''def run() -> int:
    parser=Parser()
    aa=parser._const_eval(None)
    bb=parser._const_eval(BinOp(op='+',left=Literal(value=1)))
    return 42 if aa is None and bb is None else 0
''',
'hex literal operation preserves caller field snapshot':'''def run() -> int:
    parser=Parser()
    value=Literal(value=0xffffffffffffffffffffffffffffffff)
    before=value.value
    result=parser._const_eval(value)
    value.value=False
    if isinstance(before,int):
        return 42 if hex(before)=='0xffffffffffffffffffffffffffffffff' and result=='0xffffffffffffffffffffffffffffffff' else 0
    return 0
''',
}
REJECT={
'opaque hex requires integer local proof':'''def run(value: str | int | float | bool | list[Node | None] | None) -> int:
    text=hex(value)
    return 42
''',
'hex builtin cannot be shadowed':'''def hex(value: int) -> str:
    return 'bad'
def run() -> int:
    return 42
''',
'exact conversion requires checked-error integration':'''def run() -> int:
    text='999999999999999999999999999999'
    try:
        value=str(int(text))
    except ValueError:
        value=''
    return 42
''',
}
if __name__=='__main__':sys.exit(run_cases(base=BASE,score='',cases=CASES,reject=REJECT))
