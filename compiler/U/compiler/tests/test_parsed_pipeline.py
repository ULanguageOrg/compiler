"""Already-parsed AST backend parity, strict diagnostics and audit transport."""
import copy
import os
import pathlib
import sys
sys.path[:0]=[str(pathlib.Path(__file__).resolve().parents[1]),str(pathlib.Path(__file__).resolve().parents[2]/'tools')]
from u2c.parser import Parser
from u2c.tokenizer import tokenize
from u2c.codegen.generator import transpile,transpile_program
from u2c.ast_nodes import MapLiteral,VarDecl
from audit_native_full_parser import snapshot
from native_parser_bridge import decode_program,SnapshotError

SOURCES=[
'f run() -> I\n\tr => 42\n',
'f run() -> I\n\tfirst=20\n\tsecond=20\n\tvalues: {I}={first,second}\n\tr => values.len*42\n',
'd Item\n\tvalue: I\nf run() -> I\n\titem=Item(42)\n\tr => item.value\n',
'f run(text: S +N,other: S +N) -> I\n\t(text != none && other == none) & r => text.length\n\tr => 0\n',
'f run() -> I\n\tvalues=[1,2,3]\n\tother=values.filter(xx => xx>1).map(xx => xx+1)\n\tr => other.length+40\n',
]
checks=0
def packet(source):
    tokens=tokenize(source);parser=Parser(tokens);program=parser.parse_program()
    return {'status':'parsed','ast':snapshot(program,{}),'errors':parser.errors,
            'token_errors':[f'Line {token.line}: {token.value}' for token in tokens if token.kind=='ERROR'],
            'pos':parser.pos}

for source in SOURCES:
    for optimize in (False,True):
        control,errors,_=transpile(source,run_optimizations=optimize);assert not errors,errors
        wire=packet(source);program=decode_program(wire)
        c,errors,_=transpile_program(source,program,wire['token_errors'],wire['errors'],run_optimizations=optimize)
        assert not errors,errors
        assert c==control,'parsed backend differs'
        checks+=1

wire=packet(SOURCES[1]);program=decode_program(wire)
literal=next(stmt.init for stmt in program.body[0].body if isinstance(stmt,VarDecl) and isinstance(stmt.init,MapLiteral))
assert literal.elements[0] is literal.pairs[0][0]
assert literal.elements[1] is literal.pairs[1][0]
assert literal.pairs[0][1] is not literal.pairs[0][0]
checks+=3

saved=os.environ.get('U_FORCE_CODEGEN');os.environ['U_FORCE_CODEGEN']='1'
try:
    for source,token_errors,parse_errors in [
        (SOURCES[0],['lexer sentinel'],[]),
        (SOURCES[0],[],['parser sentinel']),
        ('f run() -> I\n\tr => unknown_name\n',[],[]),
    ]:
        program=decode_program(packet(source))
        c,errors,_=transpile_program(source,program,token_errors,parse_errors)
        assert c is None and errors,(c,errors)
        checks+=1
finally:
    if saved is None:os.environ.pop('U_FORCE_CODEGEN',None)
    else:os.environ['U_FORCE_CODEGEN']=saved

bad=[]
wire=packet(SOURCES[0])
item=copy.deepcopy(wire);item['ast']=['ref',1000];bad.append(item)
item=copy.deepcopy(wire);item['ast'][-1]=2;bad.append(item)
item=copy.deepcopy(wire);item['ast'][2]['injected']=['none'];bad.append(item)
item=copy.deepcopy(wire);item['ast'][2]['line']=['int','00'];bad.append(item)
item=copy.deepcopy(wire);item['ast'][2]['line']=['bool',True];bad.append(item)
item=copy.deepcopy(wire);item['ast'][1]='Unknown';bad.append(item)
item=copy.deepcopy(wire);item.pop('token_errors');bad.append(item)
for item in bad:
    try:decode_program(item)
    except SnapshotError:checks+=1
    else:raise AssertionError('invalid native snapshot accepted')
print('PASS',checks,'parsed-pipeline and snapshot contract checks')

