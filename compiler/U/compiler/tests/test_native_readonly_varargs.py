"""Actual Parser.match_op and closed-use readonly homogeneous varargs.

Selected production method bodies and complete initializer/Token are retained.
No arbitrary variadic Python calling convention or complete parser claim.
"""
import ast,pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT
from test_native_token_literals import TOKEN
from test_native_ast_text_parts import main as run_cases
nodes=ast.parse((ROOT/'u2c/ast_nodes.py').read_text());tokens=ast.parse((ROOT/'u2c/tokenizer.py').read_text());parser=next(n for n in ast.parse((ROOT/'u2c/parser.py').read_text()).body if isinstance(n,ast.ClassDef) and n.name=='Parser')
METHODS={'__init__','_is_signal_comment','peek','peek_at','advance','_op_at','_layout_at','match_op','_copy_depth','_uint_token_in_range','_dedent_below'}
BASE='from dataclasses import dataclass,field\nfrom typing import List,Optional\n'+'\n'.join(ast.unparse(n) for n in nodes.body if isinstance(n,ast.ClassDef) and n.name in {'Node','Identifier','Block'})+'\n'+'\n'.join(ast.unparse(n) for n in tokens.body if isinstance(n,ast.Assign) and all(isinstance(t,ast.Name) and t.id.startswith('TK_') for t in n.targets))+'\n'+TOKEN+'\nclass Parser:\n'+'\n'.join('    '+line for method in parser.body if isinstance(method,ast.FunctionDef) and method.name in METHODS for line in ast.unparse(method).splitlines())+'\n'
CASES={
'actual nullable lookahead helpers preserve cursor and classify layout':'''def run() -> int:
    op=Token('OP','(',1,1)
    line=Token('NEWLINE','\\n',1,2)
    dedent=Token('DEDENT',0,2,1)
    tokens: list[Token]=[op,line,dedent]
    parser=Parser(tokens)
    return 42 if parser._op_at(0,'(') and not parser._op_at(0,')') and not parser._op_at(3,'(') and not parser._layout_at(0) and parser._layout_at(1) and parser._layout_at(2) and not parser._layout_at(3) and parser.pos==0 else 0
''',
'text-list deletion preserves an existing list alias':'''def run() -> int:
    values: list[str]=['é😀','second','third']
    alias=values
    del values[1:]
    alias.append('again')
    return 42 if len(values)==2 and len(alias)==2 and values[0]=='é😀' and values[1]=='again' else 0
''',
'negative empty and oversized tail deletion uses Python slice bounds':'''def run() -> int:
    values: list[str]=['one','two','three']
    del values[-1:]
    del values[42:]
    if len(values)!=2:
        return 0
    del values[-2147483648:]
    values.append('kept')
    del values[:]
    return 42 if len(values)==0 else 0
''',
'actual parser diagnostic list deletion retains external aliases':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    alias=parser.errors
    parser.errors.append('first')
    alias.append('temporary')
    del parser.errors[1:]
    alias.append('last')
    return 42 if len(alias)==2 and len(parser.errors)==2 and parser.errors[0]=='first' and parser.errors[1]=='last' else 0
''',
'actual dedent helper compares arbitrary-width levels exactly':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    level=Token('INDENT',1267650600228229401496703205376,1,1)
    below=Token('DEDENT',1267650600228229401496703205375,1,2)
    equal=Token('DEDENT',1267650600228229401496703205376,1,3)
    above=Token('DEDENT',1267650600228229401496703205377,1,4)
    value=level.value
    return 42 if parser._dedent_below(below,value) and not parser._dedent_below(equal,value) and not parser._dedent_below(above,value) and len(parser.errors)==0 else 0
''',
'actual empty operator varargs do not advance':'''def run() -> int:
    first=Token('OP','+',1,2)
    tokens: list[Token]=[first]
    parser=Parser(tokens)
    event=parser.match_op()
    return 42 if event is None and parser.pos==0 else 0
''',
'actual matching operator preserves token identity and advances once':'''def run() -> int:
    first=Token('OP','+',1,2)
    tokens: list[Token]=[first]
    parser=Parser(tokens)
    event=parser.match_op('-','+','*')
    if event is None:
        return 0
    return 42 if parser.pos==1 and id(event)==id(first) else 0
''',
'actual unmatched scalar kind and payload remain unmatched':'''def run() -> int:
    first=Token('OP',42,1,2)
    tokens: list[Token]=[first]
    parser=Parser(tokens)
    event=parser.match_op('42','+')
    return 42 if event is None and parser.pos==0 else 0
''',
'actual operator matcher retains production comment skipping':'''def run() -> int:
    comment=Token('COMMENT','// ordinary',1,2)
    first=Token('OP','+',2,1)
    tokens: list[Token]=[comment,first]
    parser=Parser(tokens)
    event=parser.match_op('+','-')
    if event is None:
        return 0
    return 42 if parser.pos==2 and id(event)==id(first) else 0
''',
'readonly function rest preserves order indexing length and truth':'''def inspect(start: int,*values: str) -> int:
    total=start
    for value in values:
        total+=len(value)
    if bool(values):
        return total+len(values[0])+len(values[-1])
    return total
def run() -> int:
    return inspect(30,'ab','cd')+inspect(4)
''',
'actual cursor consumes leading comments and leaves signal comments':'''def run() -> int:
    ordinary=Token('COMMENT','/* skipped */',1,1)
    first=Token('OP','-',1,15)
    signal=Token('COMMENT','// break',1,17)
    tokens: list[Token]=[ordinary,first,ordinary,signal]
    parser=Parser(tokens)
    event=parser.advance()
    before=parser.pos
    second=parser.advance()
    return 42 if id(event)==id(first) and before==3 and id(second)==id(signal) and parser.pos==4 else 0
''',
'actual copy-depth helper accepts I32 endpoints and boolean tags':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    low=Token('INT',-2147483648,1,1)
    high=Token('INT',2147483647,1,2)
    yes=Token('INT',True,1,3)
    no=Token('INT',False,1,4)
    return 42 if parser._copy_depth(low)==-2147483648 and parser._copy_depth(high)==2147483647 and parser._copy_depth(yes)==1 and parser._copy_depth(no)==0 and len(parser.errors)==0 else 0
''',
'actual oversized copy-depth helper emits an explicit diagnostic':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    wide=Token('INT',1267650600228229401496703205376,7,9)
    depth=parser._copy_depth(wide)
    return 42 if depth==1 and len(parser.errors)==1 and parser.errors[0]=='Line 7: copy depth requires an I32 integer' else 0
''',
'actual U32 checker compares wide integers without narrowing':'''def run() -> int:
    tokens: list[Token]=[]
    parser=Parser(tokens)
    low=Token('UINT',0,1,1)
    high=Token('UINT',4294967295,1,2)
    above=Token('UINT',4294967296,1,3)
    below=Token('UINT',-1,1,4)
    wide=Token('UINT',1267650600228229401496703205376,1,5)
    return 42 if parser._uint_token_in_range(low) and parser._uint_token_in_range(high) and not parser._uint_token_in_range(above) and not parser._uint_token_in_range(below) and not parser._uint_token_in_range(wide) else 0
''',
}
REJECT={
'tail deletion cannot be forged as a Python method':'''def run() -> int:
    values: list[str]=['one']
    values.py_truncate_from(0)
    return 42
''',
'stepped deletion still needs a general mutation proof':'''def run() -> int:
    values: list[str]=['one','two','three']
    del values[::2]
    return 42
''',
'oversized deletion bound cannot narrow to I32':'''def run() -> int:
    values: list[str]=['one']
    del values[1267650600228229401496703205376:]
    return 42
''',
'varargs tuple cannot escape as a list':'''def escape(*values: str):
    return values
def run() -> int:
    return 42
''',
'varargs tuple cannot acquire list mutation':'''def mutate(*values: str) -> int:
    values.append('x')
    return 42
def run() -> int:
    return mutate('a')
''',
'varargs function alias needs calling convention lowering':'''def inspect(*values: str) -> int:
    return len(values)
def run() -> int:
    other=inspect
    return other('a')
''',
'shadowed function name cannot get static rest packing':'''def inspect(*values: str) -> int:
    return len(values)
def other(inspect) -> int:
    return inspect('a')
def run() -> int:
    return 42
''',
'effectful rest arguments still require ordering proof':'''def inspect(*values: str) -> int:
    return len(values)
def value() -> str:
    return 'a'
def run() -> int:
    return inspect(value(),value())
''',
'unpacked rest arguments remain unsupported':'''def inspect(*values: str) -> int:
    return len(values)
def run() -> int:
    values: list[str]=['a']
    return inspect(*values)
''',
}
if __name__=='__main__':sys.exit(run_cases(base=BASE,score='',cases=CASES,reject=REJECT))
