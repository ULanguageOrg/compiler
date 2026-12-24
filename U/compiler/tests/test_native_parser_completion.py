"""Strict scalar-pair, nullable-AST exception and branch-scope tests."""
import ast
import pathlib
import sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_native_literal_values import BASE, VALUE
from test_native_ast_text_parts import main as run_cases

PARSER=ast.parse((pathlib.Path(__file__).resolve().parents[1]/'u2c/parser.py').read_text())
ERROR=next(method for cls in PARSER.body if isinstance(cls,ast.ClassDef) and cls.name=='Parser'
           for method in cls.body if isinstance(method,ast.FunctionDef) and method.name=='_error')
CASES={
'actual compatibility error method accepts int and text':'''class Reporter:
    def __init__(self) -> None:
        self.errors: list[str]=[]
'''+''.join('    '+line+'\n' for line in ast.unparse(ERROR).splitlines())+'''def run() -> int:
    reporter=Reporter()
    reporter._error('plain')
    reporter._error(7,'bad')
    reporter._error('named','again')
    return 42 if len(reporter.errors)==3 and reporter.errors[0]=='plain' and reporter.errors[1]=='Line 7: bad' and reporter.errors[2]=='Line named: again' else 0
''',
'scalar pair return and exact string extraction':'''def pick(value: int | str) -> int | str:
    return value
def show(value: int | str) -> str:
    return str(value)
def run() -> int:
    first=pick(42)
    second=pick('é😀')
    return 42 if show(first)=='42' and show(second)=='é😀' else 0
''',
'all supported raised types reach nullable AST catch':'''def risky(which: int) -> Node | None:
    if which==0:
        raise ValueError('bad')
    if which==1:
        raise TypeError('bad')
    if which==2:
        raise IndexError('bad')
    if which==3:
        raise RuntimeError('bad')
    raise SyntaxError('bad')
def recover(which: int) -> Node | None:
    try:
        child=risky(which)
        return child
    except Exception:
        return None
def run() -> int:
    total=37
    for which in range(5):
        if recover(which) is None:
            total+=1
    return total
''',
'method catch retains self parameter and default argument':'''class Reader:
    def __init__(self) -> None:
        self.line: int=42
    def read(self,bad: bool=False) -> Node | None:
        try:
            if bad:
                raise SyntaxError('bad')
            return Node(line=self.line)
        except Exception:
            return None
def run() -> int:
    reader=Reader()
    first=reader.read()
    second=reader.read(True)
    if first is not None and second is None:
        return first.line
    return 0
''',
'nested catches restore handlers on success and failure':'''def inner(bad: bool) -> Node | None:
    try:
        if bad:
            raise ValueError('inner')
        return Node(line=1)
    except Exception:
        return None
def outer(bad: bool) -> Node | None:
    try:
        child=inner(bad)
        if child is None:
            raise RuntimeError('outer')
        return child
    except Exception:
        return None
def run() -> int:
    total=10
    for index in range(32):
        first=outer(False)
        second=outer(True)
        if first is not None and second is None:
            total+=first.line
    return total
''',
'null return and exception fallback differ from an object':'''def read(choice: int) -> Node | None:
    try:
        if choice==0:
            return None
        if choice==1:
            raise ValueError('bad')
        return Node(line=42)
    except Exception:
        return None
def run() -> int:
    first=read(0)
    second=read(1)
    third=read(2)
    if first is None and second is None and third is not None:
        return third.line
    return 0
''',
'text index ValueError crosses a helper call':'''def find(text: str) -> int:
    return text.index('missing')
def read(text: str) -> Node | None:
    try:
        index=find(text)
        return Node(line=index)
    except Exception:
        return None
def run() -> int:
    return 42 if read('kept') is None else 0
''',
'text subscript IndexError reaches nullable catch':'''def read(text: str) -> Node | None:
    try:
        word=text[20]
        return Node(line=len(word))
    except Exception:
        return None
def run() -> int:
    return 42 if read('é😀') is None else 0
''',
'float grammar ValueError reaches nullable catch':'''def read() -> Node | None:
    try:
        value=Literal(value=float('bad'))
        return value
    except Exception:
        return None
def run() -> int:
    return 42 if read() is None else 0
''',
'integer grammar ValueError reaches nullable catch':'''def read() -> Node | None:
    try:
        value=Literal(value=int('nothex',16))
        return value
    except Exception:
        return None
def run() -> int:
    return 42 if read() is None else 0
''',
'message evaluation occurs once and mutation survives':'''def message(state: Node) -> str:
    state.line=state.line+1
    return 'bad'
def read(state: Node) -> Node | None:
    try:
        raise ValueError(message(state))
    except Exception:
        return None
def run() -> int:
    state=Node(line=41)
    failed=read(state)
    return state.line if failed is None else 0
''',
'branch locals survive nested loop scopes':'''def run() -> int:
    total=0
    for index in range(2):
        if index==0:
            label='é😀'
            amount=19
        else:
            label='x'
            amount=20
        total+=len(label)+amount
    return total
''',
'nullable object branch joins preserve objects':'''def choose(line: int) -> Node | None:
    return Node(line=line)
def run() -> int:
    total=0
    for index in range(2):
        if index==0:
            child: Node | None=choose(20)
        else:
            child=choose(22)
        if child is not None:
            total+=child.line
    return total
''',
'separate terminal branches may reuse scalar locals':'''def read(first: bool) -> int:
    if first:
        text='é😀'
        return len(text)
    if not first:
        text='kept'
        return len(text)
    return 0
def run() -> int:
    return read(True)+read(False)+36
''',
}
WIDE='0x1'+'0'*4000
CASES['wide literal storage and comparison do not format decimal']=f'''def positive(value: {VALUE}) -> bool:
    if isinstance(value,int):
        return value>0 and hex(value)=="{WIDE}"
    return False
def run() -> int:
    event=Literal(value={WIDE})
    return 42 if positive(event.value) else 0
'''
CASES['wide integer formatting retains Python ValueError']=f'''def show(value: {VALUE}) -> str:
    if isinstance(value,int):
        return str(value)
    return ''
def read() -> Node | None:
    try:
        event=Literal(value={WIDE})
        text=show(event.value)
        return Node(line=len(text))
    except Exception:
        return None
def run() -> int:
    return 42 if read() is None else 0
'''
REJECT={
'selective catch still requires explicit lowering':'''def read() -> Node | None:
    try:
        value=Node(line=42)
        return value
    except ValueError:
        return None
def run() -> int:
    return 42
''',
'finally cannot be dropped':'''def read(state: Node) -> Node | None:
    try:
        return state
    except Exception:
        return None
    finally:
        state.line=42
def run() -> int:
    return 42
''',
'exception objects cannot escape':'''def read() -> Node | None:
    try:
        return Node(line=42)
    except Exception as exc:
        return None
def run() -> int:
    return 42
''',
'non-null declared return cannot claim null recovery':'''def read() -> Node:
    try:
        value=Node(line=42)
        return value
    except Exception:
        return None
def run() -> int:
    return 42
''',
'exception causes require their own semantics':'''def read() -> Node | None:
    raise ValueError('bad') from None
def run() -> int:
    return 42
''',
'private exception operations cannot be forged':'''def run() -> int:
    'bad'.py_raise_exception(101)
    return 42
''',
'private integer carriers cannot be forged':'''def run() -> int:
    value='ff'.py_int_carrier(16)
    return 42
''',
'wider literal domain cannot silently enter a pair':f'''def pair(value: int | str) -> str:
    return str(value)
def read(value: {VALUE}) -> str:
    return pair(value)
def run() -> int:
    return 42
''',
'hoisted defaults cannot replace unbound-local failure':'''def read(flag: bool) -> int:
    if flag:
        value=42
    return value
def run() -> int:
    return read(False)
''',
}

for label,value in [('float','1.5'),('boolean','True'),('null','None')]:
    REJECT['wrong primitive cannot enter exact pair: '+label]='def pair(value: int | str) -> str:\n    return str(value)\ndef run() -> int:\n    result=pair('+value+')\n    return 42\n'

if __name__=='__main__':sys.exit(run_cases(cases=CASES,reject=REJECT,base=BASE,score=''))

