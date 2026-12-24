"""Strict linked model/checked-error builds through the public API and CLIs."""
import argparse
import ast
import json
import pathlib
import subprocess
import sys
import tempfile
import time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT, convert, link, run_native
RELEASE = ROOT.parent
MODELS = '''from dataclasses import dataclass, field
@dataclass
class Node:
    value: int = 0
    children: "list[Node | None]" = field(default_factory=list)
    def __post_init__(self) -> None:
        self.value = self.value + 1
@dataclass
class Branch(Node):
    extra: int = 2
    def __post_init__(self) -> None:
        super().__post_init__()
        self.value = self.value + self.extra
'''
CHECKED = '''def read(value: int) -> int:
    if value < 0:
        raise ValueError('bad')
    return value
def safe(value: int) -> int:
    try:
        return read(value)
    except ValueError as exc:
        return len(str(exc))
'''
CASES = {
'linked model lifecycle': ({'pkg.nodes': MODELS,
 'pkg.main': '''from .nodes import Node, Branch
def inspect(node: Node | None) -> int:
    return 42 if isinstance(node, (Node, Branch)) else 0
def run() -> int:
    item = Branch(39)
    item.children.append(None)
    item.children.append(item)
    other = Branch()
    return item.value if inspect(item) == 42 and inspect(None) == 0 and len(other.children) == 0 else 0
'''}, {'closed_model': True}),
'linked checked exceptions': ({'pkg.errors': CHECKED, 'pkg.main': '''from .errors import safe
def run() -> int:
    return safe(39) + safe(-1)
'''}, {'checked_exceptions': True}),
'linked models and checked exceptions': ({'pkg.nodes': MODELS, 'pkg.errors': CHECKED,
 'pkg.main': '''from .nodes import Branch
from .errors import safe
def run() -> int:
    item = Branch(36)
    return item.value + safe(-1)
'''}, {'closed_model': True, 'checked_exceptions': True}),
}

production=ast.parse((ROOT/'u2c/ast_nodes.py').read_text())
AST_SOURCE='from dataclasses import dataclass,field\nfrom typing import List,Optional\n'+'\n'.join(
    ast.unparse(n) for n in production.body if isinstance(n,ast.ClassDef)
    and n.name in {'Node','Identifier','AsyncYield','ErrorThrow'})+'\n'
DECODER='''from .nodes import Node, Identifier, AsyncYield
def amount(value: Node | int | None) -> int:
    if value is None:
        return 0
    if isinstance(value,int):
        return value
    return value.line
'''
CASES['linked production AST sums']=({'pkg.nodes':AST_SOURCE,'pkg.main':DECODER+'''def run() -> int:
    first=AsyncYield(ms=Identifier(line=40))
    second=AsyncYield(ms=2)
    return amount(value=first.ms)+amount(value=second.ms)
'''},{'closed_model':True})
CASES['linked AST sums and checked errors']=({'pkg.nodes':AST_SOURCE,'pkg.errors':CHECKED,
    'pkg.main':DECODER.replace('def amount','from .errors import safe\ndef amount')+'''def run() -> int:
    event=AsyncYield(ms=39)
    return amount(event.ms)+safe(-1)
'''},{'closed_model':True,'checked_exceptions':True})


PAIR_DECODER='''from .nodes import Node, Identifier, ErrorThrow
def amount(event: ErrorThrow) -> int:
    total=0
    for key,value in event.pairs:
        if key is not None:
            total+=len(key)
        if value is not None:
            total+=value.line
    return total
'''
CASES['linked production AST tuple fields']=({'pkg.nodes':AST_SOURCE,'pkg.main':PAIR_DECODER+'''def run() -> int:
    pairs: list[tuple[str | None,Node | None]]=[('é😀',Identifier(line=40)),(None,None)]
    return amount(ErrorThrow(pairs=pairs))
'''},{'closed_model':True})
CASES['linked AST tuples and checked errors']=({'pkg.nodes':AST_SOURCE,'pkg.errors':CHECKED,
 'pkg.main':PAIR_DECODER.replace('def amount','from .errors import safe\ndef amount')+'''def run() -> int:
    pairs: list[tuple[str | None,Node | None]]=[('abc',Identifier(line=36))]
    return amount(ErrorThrow(pairs=pairs))+safe(-1)
'''},{'closed_model':True,'checked_exceptions':True})

CONFLICT_SOURCE=AST_SOURCE+'\n'.join(ast.unparse(n) for n in production.body
    if isinstance(n,ast.ClassDef) and n.name in {'Block','ErrorDispatch','EventHandler','MapLiteral'})+'\n'
CONFLICT_DECODER='''from .nodes import Node,Identifier,ErrorDispatch,EventHandler,ErrorThrow,MapLiteral,AsyncYield
def amount(node: Node) -> int:
    if isinstance(node,ErrorDispatch):
        return len(node.handlers)
    if isinstance(node,EventHandler):
        handlers=node.handlers
        if handlers is None:
            return 1
        return len(handlers)
    if isinstance(node,ErrorThrow):
        total=0
        for key,value in node.pairs:
            if key is not None:
                total+=len(key)
            if value is not None:
                total+=value.line
        return total
    if isinstance(node,MapLiteral):
        total=0
        for key,value in node.pairs:
            if key is not None:
                total+=key.line
            if value is not None:
                total+=value.line
        return total
    if isinstance(node,AsyncYield):
        payload=node.ms
        if payload is None:
            return 0
        if isinstance(payload,int):
            return payload
        return payload.line
    return 0
'''
CONFLICT_RUN='''def run() -> int:
    child=Identifier(line=10)
    named: list[tuple[str | None,Node | None]]=[('é😀',child)]
    mapped: list[tuple[Node | None,Node | None]]=[(child,child)]
    handlers: list[Node | None]=[None,None]
    nodes: list[Node | None]=[ErrorThrow(pairs=named),MapLiteral(pairs=mapped),ErrorDispatch(handlers=handlers),EventHandler(),AsyncYield(ms=7)]
    total=0
    for node in nodes:
        if node is not None:
            total+=amount(node)
    return total
'''
CASES['linked conflicting AST fields and tagged values']=({'pkg.nodes':CONFLICT_SOURCE,
    'pkg.main':CONFLICT_DECODER+CONFLICT_RUN},{'closed_model':True})
CASES['linked conflicting fields sums and checked errors']=({'pkg.nodes':CONFLICT_SOURCE,'pkg.errors':CHECKED,
    'pkg.main':'from .errors import safe\n'+CONFLICT_DECODER+CONFLICT_RUN.replace('ms=7','ms=4').replace('return total\n','return total+safe(-1)\n')},
    {'closed_model':True,'checked_exceptions':True})

TEXT_SOURCE=AST_SOURCE+'\n'.join(ast.unparse(n) for n in production.body
    if isinstance(n,ast.ClassDef) and n.name in {'Block','Interp','TemplateLiteral'})+'\n'
TEXT_DECODER='''from .nodes import Node,Identifier,Interp,TemplateLiteral,Block,AsyncYield
def score(value: str | Node) -> int:
    if isinstance(value,str):
        return len(value)
    return value.line
def amount(node: Node) -> int:
    if isinstance(node,Interp):
        parts=node.parts
        if parts is None:
            return 0
        total=0
        for part in parts:
            total+=score(part)
        return total
    if isinstance(node,AsyncYield):
        value=node.ms
        if value is None:
            return 0
        if isinstance(value,int):
            return value
        return value.line
    return 0
'''
CASES['linked interpolation fields retain list aliases']=({'pkg.nodes':TEXT_SOURCE,
    'pkg.main':TEXT_DECODER+'''def run() -> int:
    child=Identifier(line=39)
    parts: list[str | Node]=['é😀',child]
    first=Interp(parts=parts)
    second=TemplateLiteral(parts=parts)
    second.parts.append('a')
    return amount(first)
'''},{'closed_model':True})
CASES['linked text parts integer sums and checked errors']=({'pkg.nodes':TEXT_SOURCE,'pkg.errors':CHECKED,
    'pkg.main':'from .errors import safe\n'+TEXT_DECODER+'''def run() -> int:
    child=Identifier(line=37)
    parts: list[str | Node]=['é😀',child]
    first=Interp(parts=parts)
    value=AsyncYield(ms=0)
    return amount(first)+amount(value)+safe(-1)
'''},{'closed_model':True,'checked_exceptions':True})

LAMBDA_SOURCE=AST_SOURCE+'\n'.join(ast.unparse(n) for n in production.body
    if isinstance(n,ast.ClassDef) and n.name in {'ModType','Lambda','ListDestructure','Block'})+'\n'
LAMBDA_DECODER='''from .nodes import ModType,Lambda,ListDestructure
def amount(value: str | tuple[str,ModType] | ListDestructure) -> int:
    if isinstance(value,str):
        return len(value)
    if isinstance(value,tuple):
        name,typ=value
        return len(name)+len(typ.base)
    names=value.names
    if names is None:
        return 0
    return len(names)
def total(event: Lambda) -> int:
    result=0
    for value in event.params:
        result+=amount(value)
    return result
'''
LAMBDA_RUN='''def run() -> int:
    typ=ModType.parse('U+R')
    pattern=ListDestructure(names=['a','b'])
    params: list[str | tuple[str,ModType] | ListDestructure]=['é😀',('typed',typ),pattern]
    event=Lambda(params=params)
    return total(event)+30
'''
CASES['linked actual Lambda alternatives and ModType']=({'pkg.nodes':LAMBDA_SOURCE,
    'pkg.main':LAMBDA_DECODER+LAMBDA_RUN},{'closed_model':True})
CASES['linked Lambda alternatives and checked errors']=({'pkg.nodes':LAMBDA_SOURCE,'pkg.errors':CHECKED,
    'pkg.main':'from .errors import safe\n'+LAMBDA_DECODER+LAMBDA_RUN.replace('total(event)+30','total(event)+27+safe(-1)')},
    {'closed_model':True,'checked_exceptions':True})



LITERAL_SOURCE='from dataclasses import dataclass,field\n'+'\n'.join(ast.unparse(n) for n in production.body if isinstance(n,ast.ClassDef) and n.name in {'Node','Literal','Identifier','Block'})+'\n'
LITERAL_DECODER='''from .nodes import Node,Literal,Identifier,Block
def amount(value: str | int | float | bool | list[Node | None] | None) -> int:
    if value is None:
        return 0
    if isinstance(value,bool):
        return 4
    if isinstance(value,int):
        return 20 if str(value)=='1267650600228229401496703205377' else 0
    if isinstance(value,float):
        return 3 if value==0.125 else 0
    if isinstance(value,str):
        return len(value)
    return len(value)
'''
LITERAL_RUN='''def run() -> int:
    aa=Literal(value=1267650600228229401496703205377)
    bb=Literal(value=True)
    cc=Literal(value=0.125)
    dd=Literal(value='é\\x00😀')
    nodes: list[Node | None]=[None,None]
    ee=Literal(value=nodes)
    return amount(aa.value)+amount(bb.value)+amount(cc.value)+amount(dd.value)+amount(ee.value)+10
'''
CASES['linked production Literal six exact alternatives']=({'pkg.nodes':LITERAL_SOURCE,
    'pkg.main':LITERAL_DECODER+LITERAL_RUN},{'closed_model':True})
CASES['linked Literal alternatives and checked errors']=({'pkg.nodes':LITERAL_SOURCE,'pkg.errors':CHECKED,
    'pkg.main':'from .errors import safe\n'+LITERAL_DECODER+LITERAL_RUN.replace('+10\n','+7+safe(-1)\n')},
    {'closed_model':True,'checked_exceptions':True})



# Link the actual new helper module and selected production evaluator body.
# This is a typed component integration test, not a complete parser build.
CONST_NODES='from dataclasses import dataclass,field\n'+'\n'.join(
    ast.unparse(n) for n in production.body if isinstance(n,ast.ClassDef)
    and n.name in {'Node','Literal','Identifier','BinOp'})+'\n'
_parser=ast.parse((ROOT/'u2c/parser.py').read_text())
_parser_class=next(n for n in _parser.body if isinstance(n,ast.ClassDef) and n.name=='Parser')
_const_eval=next(n for n in _parser_class.body if isinstance(n,ast.FunctionDef) and n.name=='_const_eval')
CONST_EVALUATOR='from .nodes import Node,Literal,Identifier,BinOp\nfrom .int_text import hex_add,hex_subtract,hex_multiply\nclass Parser:\n'+'\n'.join('    '+line for line in ast.unparse(_const_eval).splitlines())+'\n'
CASES['linked actual exact constant evaluator']=({'pkg.nodes':CONST_NODES,
    'pkg.int_text':(ROOT/'u2c/int_text.py').read_text(),'pkg.evaluator':CONST_EVALUATOR,
    'pkg.main':"""from .nodes import Literal,BinOp,Identifier
from .evaluator import Parser
def run() -> int:
    parser=Parser()
    left=Literal(value=1267650600228229401496703205377)
    right=Literal(value=1267650600228229401496703205376)
    result=parser._const_eval(BinOp(op='-',left=left,right=right))
    bound=parser._const_eval(Identifier(name='64G'))
    return 42 if result=='0x1' and bound=='0x1000000000' else 0
"""},{'closed_model':True})
CASES['linked exact integer text arithmetic']=({'pkg.int_text':(ROOT/'u2c/int_text.py').read_text(),
    'pkg.main':"""from .int_text import hex_multiply,hex_subtract
def run() -> int:
    left=hex(int('  +１２３_４５６  '))
    product=hex_multiply(left,'0x10000000000000000')
    delta=hex_subtract(product,product)
    decimal=str(int(product,16))
    return 42 if delta=='0x0' and decimal=='2277361236363886404304896' else 0
"""},{})

# Select the real production shorthand builder, with its declared metadata.
MAP_NODES='from dataclasses import dataclass,field\nfrom typing import List,Optional\n'+'\n'.join(ast.unparse(n) for n in production.body if isinstance(n,ast.ClassDef) and n.name in {'Node','Identifier','MapLiteral','Block'})+'\n'
_map_builder=next(n for n in _parser_class.body if isinstance(n,ast.FunctionDef) and n.name=='_make_shorthand_map')
MAP_BUILDER='from .nodes import Node,Identifier,MapLiteral\nclass Parser:\n'+'\n'.join('    '+line for line in ast.unparse(_map_builder).splitlines())+'\n'
CASES['linked actual map shorthand builder']=({'pkg.nodes':MAP_NODES,'pkg.builder':MAP_BUILDER,
    'pkg.main':'''from .nodes import Node,Identifier
from .builder import Parser
def run() -> int:
    key=Identifier(line=42,name='key')
    pairs: list[tuple[Node | None,Node | None]]=[(key,None)]
    result=Parser()._make_shorthand_map(pairs,1,2)
    if result is None:
        return 0
    first=result.elements[0]
    aa,bb=result.pairs[0]
    if first is None:
        return 0
    if aa is None:
        return 0
    if bb is None:
        return 0
    return first.line if result.from_shorthand and id(first)==id(aa) and id(bb)!=id(aa) else 0
'''},{'closed_model':True})

TOKEN_NODES='from dataclasses import dataclass,field\nfrom typing import List,Optional\n'+'\n'.join(ast.unparse(n) for n in production.body if isinstance(n,ast.ClassDef) and n.name in {'Node','Literal','Block'})+'\n'
_token_tree=ast.parse((ROOT/'u2c/tokenizer.py').read_text())
TOKEN_SOURCE='from dataclasses import dataclass\n'+ast.unparse(next(n for n in _token_tree.body if isinstance(n,ast.ClassDef) and n.name=='Token'))+'\n'
TOKEN_BUILDER='from .nodes import Literal\nfrom .tokens import Token\nclass Parser:\n'+'\n'.join('    '+line for method in _parser_class.body if isinstance(method,ast.FunctionDef) and method.name in {'_token_literal','_plain_token_literal'} for line in ast.unparse(method).splitlines())+'\n'
for _label,_body in {
    'wide token transfer':'''def run() -> int:
    token=Token('INT',1267650600228229401496703205377,7,9)
    literal=Parser()._token_literal(token,'int')
    payload=literal.value
    if isinstance(payload,int):
        return 42 if str(payload)=='1267650600228229401496703205377' and token.__repr__()=='INT(1267650600228229401496703205377)@7:9' else 0
    return 0
''',
    'NUL plain string token transfer':'''def run() -> int:
    token=Token('STR','é\\x00😀',7,9)
    literal=Parser()._plain_token_literal(token)
    if literal is None:
        return 0
    payload=literal.value
    if isinstance(payload,str):
        return 42 if len(payload)==3 and literal.col==9 and token.__repr__()=="STR('é\\\\x00😀')@7:9" else 0
    return 0
''',
}.items():
    CASES['linked actual '+_label]=({'pkg.nodes':TOKEN_NODES,'pkg.tokens':TOKEN_SOURCE,'pkg.builder':TOKEN_BUILDER,
        'pkg.main':'from .tokens import Token\nfrom .builder import Parser\n'+_body},{'closed_model':True})

PARSER_BUILDERS='from .nodes import Node,Block,ModType,ListDestructure\nfrom typing import List\nclass Parser:\n'+'\n'.join('    '+line for method in _parser_class.body if isinstance(method,ast.FunctionDef) and method.name in {'_append_lambda_parameter','_make_paren_block'} for line in ast.unparse(method).splitlines())+'\n'
CASES['linked actual lambda name builder and Token scalar']=({'pkg.nodes':LAMBDA_SOURCE,'pkg.tokens':TOKEN_SOURCE,'pkg.builder':PARSER_BUILDERS,
    'pkg.main':'from .tokens import Token\nfrom .builder import Parser\n'+LAMBDA_DECODER+'''def run() -> int:
    parser=Parser()
    params: list[str | tuple[str,ModType] | ListDestructure]=[]
    typ=ModType('U')
    token=Token('IDENT','named',1,2)
    name=token.value
    accepted=parser._append_lambda_parameter(params,name,typ)
    return total(Lambda(params=params))+34 if accepted else 0
'''},{'closed_model':True})
CASES['linked actual paren block sequence and child aliases']=({'pkg.nodes':LAMBDA_SOURCE,'pkg.builder':PARSER_BUILDERS,
    'pkg.main':'''from .nodes import Node,Identifier
from .builder import Parser
def run() -> int:
    parser=Parser()
    left=Identifier(line=20)
    right=Identifier(line=22)
    rest: list[Node | None]=[right]
    block=parser._make_paren_block(left,rest,7,9)
    rest[0]=None
    aa=block.body[0]
    bb=block.body[1]
    if aa is None:
        return 0
    if bb is None:
        return 0
    return aa.line+bb.line if block.line==7 and block.col==9 and id(aa)==id(left) and id(bb)==id(right) else 0
'''},{'closed_model':True})

# Complete production initializer plus the actual export/diagnostic helpers,
# linked across nodes, Token, and Parser modules with no replacement bodies.
from test_native_collection_context import BASE as COLLECTION_SOURCE, CASES as COLLECTION_CASES
_collection_tree=ast.parse(COLLECTION_SOURCE)
_collection_nodes='from dataclasses import dataclass,field\nfrom typing import List,Optional\n'+'\n'.join(ast.unparse(n) for n in _collection_tree.body if isinstance(n,ast.ClassDef) and n.name not in {'Token','Parser'})+'\n'
_collection_parser='from typing import List\nfrom .nodes import Node,Export,ExprStmt,Literal\nfrom .tokens import Token\n'+ast.unparse(next(n for n in _collection_tree.body if isinstance(n,ast.ClassDef) and n.name=='Parser'))+'\n'
for _name in ('actual export preserves body and child aliases','actual checker continues past ordinary literal before annotation'):
    CASES['linked '+_name]=({'pkg.nodes':_collection_nodes,'pkg.tokens':TOKEN_SOURCE,'pkg.builder':_collection_parser,
        'pkg.main':'from .nodes import Node,Identifier,ExprStmt,Literal\nfrom .tokens import Token\nfrom .builder import Parser\n'+COLLECTION_CASES[_name]}, {'closed_model':True})

def cli_case(sources, flags, path):
    path.mkdir(parents=True, exist_ok=True)
    reference = path/'reference'
    for name, source in sources.items():
        module = reference.joinpath(*name.split('.')).with_suffix('.py')
        module.parent.mkdir(parents=True, exist_ok=True)
        (module.parent/'__init__.py').touch()
        module.write_text(source)
    expected = subprocess.run([sys.executable, '-c', 'from pkg.main import run; print(run())'], cwd=reference, text=True, capture_output=True, check=True, timeout=10)
    assert int(expected.stdout) == 42, expected.stdout
    (path/'reference.log').write_text(expected.stdout+expected.stderr)
    spec = {'entry':'pkg.main','modules':{}}
    for number, (name, source) in enumerate(sources.items()):
        filename = f'module-{number}.py'
        (path/filename).write_text(source)
        spec['modules'][name] = filename
    bundle = path/'bundle.json'
    bundle.write_text(json.dumps(spec, indent=2))
    command = [sys.executable, str(RELEASE/'tools/py2u.py'), '--strict', '--bundle', str(bundle), '-o', str(path/'out')]
    command.extend('--'+flag.replace('_','-') for flag, enabled in flags.items() if enabled)
    translation = subprocess.run(command, text=True, capture_output=True, timeout=60)
    (path/'translate.log').write_text(translation.stdout+translation.stderr)
    assert translation.returncode == 0, translation.stderr
    manifest = json.loads((path/'out/bundle.manifest.json').read_text())
    assert not manifest['unresolved_imports'], manifest
    assert all(manifest['lowering'][flag] == enabled for flag,enabled in flags.items()), manifest
    u = (path/'out/bundle.u').read_text()
    assert '// PY2U REVIEW:' not in u
    # The root compiler build emits its ordinary main wrapper. All C is
    # produced by normal compiler flows and compiled without patches.
    with (path/'out/bundle.u').open('a') as out:
        out.write('\nf main() -> I\n\tr => run()\n')
    executable = path/'native'
    build = subprocess.run([sys.executable, str(RELEASE/'u2c.py'), 'build', str(path/'out/bundle.u'), '-o', str(executable)], text=True, capture_output=True, timeout=60)
    (path/'build.log').write_text(build.stdout+build.stderr)
    assert build.returncode == 0, build.stdout+build.stderr
    result = subprocess.run([str(executable)], text=True, capture_output=True, timeout=10)
    assert result.returncode == 42, (result.returncode,result.stdout,result.stderr)
    return {'translation_exit':translation.returncode, 'build_exit':build.returncode, 'native_exit':result.returncode, 'manifest':manifest}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=pathlib.Path)
    args=parser.parse_args()
    results=[]
    with tempfile.TemporaryDirectory() as tmp:
        destination=args.output or pathlib.Path(tmp)
        destination.mkdir(parents=True, exist_ok=True)
        for number,(label,(sources,flags)) in enumerate(CASES.items()):
            try:
                u,manifest=link(sources,'pkg.main',strict=True,**flags)
                assert not manifest['unresolved_imports']
                run_native(label,u,42)
                cli=cli_case(sources,flags,destination/f'case-{number}')
                print('PASS',label,'linked CLI build and exit 42',flush=True)
                results.append({'case':label,'status':'PASS','cli':cli})
            except Exception as exc:
                results.append({'case':label,'status':'FAIL','detail':repr(exc),'stderr':str(getattr(exc,'stderr',''))[-2500:]})
                print('FAIL',results[-1],flush=True)
        # Missing modules must still reject before lowering; the flag is not
        # permission to discard an import or replace a module with a stub.
        for flags in ({'closed_model':True}, {'checked_exceptions':True}):
            try:link({'pkg.main':'from missing import value\ndef run() -> int:\n    return value\n'},'pkg.main',**flags)
            except ValueError:
                results.append({'case':'missing import '+str(flags),'status':'EXPECTED_REJECTION'})
            else:results.append({'case':'missing import '+str(flags),'status':'FAIL'})
        (destination/'summary.json').write_text(json.dumps(results,indent=2)+'\n')
    return int(any(r['status']=='FAIL' for r in results))

if __name__=='__main__':
    sys.exit(main())
