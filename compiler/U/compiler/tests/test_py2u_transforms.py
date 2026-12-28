"""Differential tests for the opt-in whole-program lowering pass."""
import pathlib,runpy,subprocess,sys,tempfile
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from u2c.codegen.generator import transpile
api=runpy.run_path(str(ROOT.parent/'tools/py2u.py'))
convert=api['convert_file']; link=api['convert_modules']
CASES={
'call site inference':'''def add(xx, yy):
    return xx + yy
def run() -> int:
    return add(20,22)
''',
'fixed point call chain':'''def leaf(xx):
    return xx + 1
def middle(xx):
    return leaf(xx)
def run() -> int:
    return middle(41)
''',
'closure late binding':'''def run() -> int:
    base = 40
    def inner(xx: int) -> int:
        return base + xx
    base = 41
    return inner(1)
''',
'closure repeated calls':'''def run() -> int:
    base = 10
    def inner(xx: int) -> int:
        return base + xx
    first = inner(1)
    base = 30
    return first + inner(1)
''',
'nested comprehension':'''def run() -> int:
    vals = [xx*yy for xx in range(1,4) for yy in range(1,4) if xx != yy]
    return len(vals)*100 + vals[0]*10 + vals[-1]
''',
'nullable local':'''def run() -> int:
    val = None
    val = 42
    if val is not None:
        return val
    return 0
''',
'nullable zero':'''def run() -> int:
    val = None
    val = 0
    if val is not None:
        return 42 + val
    return 0
''',
'nullable short circuit':'''def within(limit: int | None, value: int) -> bool:
    return limit is not None and value <= limit
def run() -> int:
    return 42 if within(10, 9) and not within(0, 1) and within(0, 0) and not within(None, 0) else 0
''',
'PEP604 nullable':'''def choose(val: int | None) -> int:
    if val is not None:
        return 42 + val
    return 1
def run() -> int:
    return choose(0) + choose(None)
''',
'empty typed list':'''def run() -> int:
    vals = []
    vals.append(40)
    vals.append(2)
    return vals[0] + vals[1]
''',
'static reflection':'''class Point:
    def __init__(self, value: int):
        self.value = value
def run() -> int:
    point = Point(42)
    if hasattr(point, 'value'):
        return getattr(point, 'value')
    return 0
''',
}


CASES.update({
'checked nullable instance keeps concrete field type': '''class Item:
    def __init__(self,value: int=42):
        self.value=value
def amount(item: Item | None) -> int:
    if isinstance(item,Item):
        return item.value
    return 0
def run() -> int:
    return amount(None)+amount(Item())
''',
'checked nullable instance predicate is null safe': '''class Item:
    def __init__(self,value: int=42):
        self.value=value
def present(item: Item | None) -> bool:
    return isinstance(item,Item)
def run() -> int:
    return 42 if present(Item()) and not present(None) else 0
''',
'checked nullable instance preserves object alias': '''class Item:
    def __init__(self,value: int=40):
        self.value=value
def amount(item: Item | None) -> int:
    if isinstance(item,Item):
        item.value=item.value+1
        return item.value
    return 0
def run() -> int:
    item=Item()
    result=amount(item)
    return result+1 if item.value==41 and amount(None)==0 else 0
''',
'checked nullable instance else uses original binding': '''class Item:
    def __init__(self,value: int=2):
        self.value=value
def amount(item: Item | None) -> int:
    if isinstance(item,Item):
        return item.value
    else:
        return 40 if item is None else 0
def run() -> int:
    return amount(Item())+amount(None)
''',
'nullable return':"""def choose(flag: bool) -> int | None:
    if flag:
        return 0
    return None
def run() -> int:
    val = choose(True)
    if val is not None:
        return val + 42
    return 1
""",
'tagged argument':"""def choose(value: int | str) -> int:
    if isinstance(value, int):
        return value
    return len(value)
def run() -> int:
    return choose(40) + choose('ab')
""",
'inferred tagged argument':"""def choose(value):
    if isinstance(value, int):
        return value
    return len(value)
def run() -> int:
    return choose(40) + choose('ab')
""",
'tagged local':"""def run() -> int:
    value = 40
    if isinstance(value, int):
        first = value
    else:
        first = len(value)
    value = 'ab'
    if isinstance(value, str):
        return first + len(value)
    return first + value
""",
'tagged return':"""def pick(flag: bool) -> int | str:
    if flag:
        return 40
    return 'ab'
def choose(value: int | str) -> int:
    if isinstance(value, int):
        return value
    return len(value)
def run() -> int:
    return choose(pick(True)) + choose(pick(False))
""",
'identity aliases':"""class Item:
    def __init__(self, value: int):
        self.value = value
def run() -> int:
    first = Item(1)
    alias = first
    second = Item(1)
    if id(first) == id(alias) and id(first) != id(second):
        return 42
    return 0
""",
'identity comparison':"""class Item:
    def __init__(self, value: int):
        self.value = value
def run() -> int:
    first = Item(1)
    alias = first
    second = Item(1)
    if first is alias and first is not second:
        return 42
    return 0
""",
'inherited constructor and dispatch':"""class Base:
    def __init__(self, value: int):
        self.value = value
    def amount(self) -> int:
        return self.value
class Child(Base):
    def __init__(self, value: int):
        super().__init__(value)
    def amount(self) -> int:
        return self.value + 2
def use(item: Base) -> int:
    return item.amount()
def run() -> int:
    item = Child(40)
    return use(item)
""",
'decimal formatting':"""def run() -> int:
    value = -7
    text = f'{value:05d}:{42:4d}'
    if text == '-0007:  42':
        return 42
    return 0
""",
'local typed exception':"""def choose(value: int) -> int:
    try:
        if value == 0:
            raise ValueError('bad')
        return 2
    except ValueError:
        return 40
def run() -> int:
    return choose(0) + choose(1)
""",
})

# Additional native coverage of the class and collection representations.
CASES.update({
 'typed empty map':"""def run() -> int:
    vals = {}
    vals['first'] = 40
    vals['second'] = 2
    return vals['first'] + vals['second']
""",
 'typed AST hierarchy':"""class Node:
    def __init__(self, line: int):
        self.line = line
    def location(self) -> int:
        return self.line
class Literal(Node):
    def __init__(self, line: int, value: int):
        super().__init__(line)
        self.value = value
    def location(self) -> int:
        return self.line + self.value
def run() -> int:
    literal = Literal(2,40)
    return literal.location()
""",
 'inferred method return':"""class Item:
    def __init__(self, value: int):
        self.value = value
    def get(self):
        return self.value
def run() -> int:
    item = Item(42)
    return item.get()
""",
})

CASES['identity map']="""class Node:
    def __init__(self, line: int):
        self.line = line
def run() -> int:
    first = Node(1)
    second = Node(1)
    table = {}
    table[id(first)] = 40
    table[id(second)] = 2
    return table[id(first)] + table[id(second)]
"""

CASES.update({
'exact decimal formatting has no bounded integer temporary':'''def run() -> int:
    text='  +000_1267650600228229401496703205377  '
    return 42 if str(int(text))=='1267650600228229401496703205377' else 0
''',
'exact hexadecimal formatting accepts Unicode decimal input':'''def run() -> int:
    text='\u2003-١٢٣\u202f'
    return 42 if hex(int(text))=='-0x7b' else 0
''',
'exact hexadecimal input formats beyond U64':'''def run() -> int:
    text='-0X_10000000000000000000000001'
    return 42 if str(int(text,base=16))=='-1267650600228229401496703205377' else 0
''',
'exact repr formatting shares decimal semantics':'''def run() -> int:
    text='000_18446744073709551616'
    return 42 if repr(int(text))=='18446744073709551616' else 0
''',
'nullable string needs a structural nonnull branch':'''def amount(text: str | None) -> str:
    if text is not None:
        return hex(int(text))
    return ''
def run() -> int:
    return 42 if amount(None)=='' and amount('18446744073709551616')=='0x10000000000000000' else 0
''',
'exact integer parsing evaluates its argument once':'''class State:
    def __init__(self):
        self.calls=0
def text(state: State) -> str:
    state.calls=state.calls+1
    return '18446744073709551616'
def run() -> int:
    state=State()
    result=hex(int(text(state)))
    return 42 if result=='0x10000000000000000' and state.calls==1 else 0
''',
})
def check(name,src):
    ns={};exec(src,ns);expected=ns['run'](); u=convert(src,name,strict=True,advanced=True)
    run_native(name,u,expected)

def run_native(name,u,expected):
    for opt in (False,True):
        c,err,_=transpile(u,run_optimizations=opt);assert not err,(err,u)
        with tempfile.TemporaryDirectory() as d:
            f=pathlib.Path(d)/'test.c';f.write_text(c+'\nint main(void){printf("%d\\n",u_run());return 0;}\n')
            subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if opt else '-O0','-I',str(ROOT/'u2c/runtime'),str(f),'-lm','-o',d+'/test'],check=True,capture_output=True,timeout=30)
            actual=int(subprocess.check_output([d+'/test'],text=True,timeout=5));assert actual==expected,(expected,actual,u)
        print('PASS',name,'optimized' if opt else 'unoptimized',flush=True)

if __name__=='__main__':
    fail=0
    for name,src in CASES.items():
        try:check(name,src)
        except Exception as e:fail+=1; print('FAIL',name,repr(e),getattr(e,'stderr',b'')[-2000:],flush=True)
    try:
        sources={'pkg.helper': 'def add(value: int) -> int:\n    return value + 1\n', 'pkg.main': 'from .helper import add as increment\nimport pkg.helper as tools\ndef run() -> int:\n    return increment(19) + tools.add(21)\n'}
        code,manifest=link(sources,'pkg.main');assert manifest['order']==['pkg.helper','pkg.main'];run_native('closed module linking',code,42)
    except Exception as e:fail+=1;print('FAIL closed module linking',repr(e),getattr(e,'stderr',b'')[-2000:])
    for name,src in {
      'shadowed instance class operand': 'class Item:\n    def __init__(self, value: int=42):\n        self.value=value\ndef choose(item: Item | None, Item: int) -> int:\n    if isinstance(item, Item):\n        return item.value\n    return 0\n',
      'instance proof binding reassigned': 'class Item:\n    def __init__(self, value: int=42):\n        self.value=value\ndef choose(item: Item | None) -> int:\n    if isinstance(item, Item):\n        item=None\n        return 42\n    return 0\n',
      'escaping closure': 'def make(value: int):\n    def inner():\n        return value\n    return inner\n',
      'finally': 'def run() -> int:\n    try:\n        return 1\n    finally:\n        return 2\n',
      'dynamic reflection': 'def run(obj, name: str):\n    return getattr(obj, name)\n',
      'unsupported format': 'def run(value: float) -> str:\n    return f"{value:.2f}"\n',
      'exact parse dynamic base': 'def run(text: str, base: int) -> str:\n    return hex(int(text,base))\n',
      'exact parse constant NUL input': 'def run() -> str:\n    return str(int("1\\x00"))\n',
      'exact parse constant surrogate input': 'def run() -> str:\n    return str(int("1\\ud800"))\n',
      'exact parse nullable without proof': 'def run(text: str | None) -> str:\n    return str(int(text))\n',
      'exact parse unsupported base': 'def run(text: str) -> str:\n    return str(int(text,2))\n',
      'exact parse shadowed builtin': 'def run(text: str, hex: int) -> str:\n    return hex(int(text))\n',

    }.items():
        try:convert(src,name,strict=True,advanced=True)
        except ValueError:print('PASS rejects',name,flush=True)
        else:fail+=1;print('FAIL accepts unsupported',name,flush=True)
    try:
        convert('def run(text: str) -> str:\n    return str(int(text))\n','exact checked errors',strict=True,advanced=True,checked_exceptions=True)
    except ValueError:print('PASS rejects exact parse checked errors',flush=True)
    else:fail+=1;print('FAIL accepts exact parse checked errors',flush=True)
    try:
        source='def run(text: str, base: int) -> str:\n    return str(int(text,base))\n'
        diagnostic=convert(source,'exact diagnostic',strict=False,advanced=True)
        assert '// PY2U REVIEW:' in diagnostic and 'exact integer text:' in diagnostic
        assert '.py_int_text(' not in diagnostic
        try:convert(source,'exact diagnostic strict',strict=True,advanced=True)
        except ValueError:pass
        else:raise AssertionError('diagnostic review bypassed strict rejection')
        print('PASS exact diagnostic keeps expression and strict gate',flush=True)
    except Exception as exc:fail+=1;print('FAIL exact diagnostic gate',repr(exc),flush=True)
    for name,sources in {
      'missing module':{'main':'from missing import x\n'},
      'cyclic import':{'main':'from dep import x\ndef y(): return 1\n','dep':'from main import y\ndef x(): return 2\n'},
      'module object escape':{'main':'import dep\ndef run(): return dep\n','dep':'def x(): return 2\n'},
    }.items():
        try:link(sources,'main')
        except ValueError:print('PASS rejects',name,flush=True)
        else:fail+=1;print('FAIL accepts unsupported',name,flush=True)
    sys.exit(bool(fail))
