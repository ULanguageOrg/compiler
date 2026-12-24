"""Check precise annotations, forward references, fields vs method names and nullable serialization."""
import pathlib, sys, subprocess, tempfile
from test_py2u_transforms import check, link, run_native, convert
from u2c.codegen.generator import transpile
ROOT=pathlib.Path(__file__).resolve().parents[1]
source={'dep': 'class Value:\n    amount: int\n', 'main': 'from dep import Value as Item\ndef total(items: list["Item"]) -> int:\n    return items[0].amount + items[1].amount\ndef run() -> int:\n    items: list[Item] = []\n    items.append(Item(40))\n    items.append(Item(2))\n    return total(items)\n'}
# Use a dataclass-free constructor so the source is also valid Python.
source['dep']='class Value:\n    def __init__(self, amount: int):\n        self.amount = amount\n'
u,m=link(source,'main');run_native('nested quoted module type',u,42)
check('field named items', '''class Item:
    def __init__(self, items: int):
        self.items = items
def run() -> int:
    data = Item(42)
    return data.items
''')
# Run a native C harness against the generated serializers. All assertions
# concern actual payload values, not merely emitted C syntax.
src='''d Payload
    count: I+N
    flag: L+N
    byteval: U8+N
    number: R64+N
'''
harness='''int main(void) {
 UTree* empty=u_tree_new(U_TREE_NODE);
 Payload* missing=u_Payload____unpack____Tree(empty);
 if(missing->count||missing->flag||missing->byteval||missing->number)return 1;
 UTree* packed=u_Payload____pack__(missing);
 if(u_tree_get(packed,"count")->kind!=U_TREE_NONE)return 2;
 UTree* values=u_tree_new(U_TREE_NODE);
 u_tree_set(values,"count",u_tree_int(0));u_tree_set(values,"flag",u_tree_bool(false));
 u_tree_set(values,"byteval",u_tree_int(255));u_tree_set(values,"number",u_tree_num(0.0));
 Payload* present=u_Payload____unpack____Tree(values);
 if(!present->count||*present->count!=0||!present->flag||*present->flag||!present->byteval||*present->byteval!=255||!present->number||*present->number!=0.0)return 3;
 packed=u_Payload____pack__(present);
 if(u_tree_get(packed,"count")->kind!=U_TREE_INT||u_tree_get(packed,"count")->as.i!=0||u_tree_get(packed,"flag")->kind!=U_TREE_BOOL||u_tree_get(packed,"flag")->as.b)return 4;
 u_tree_set(values,"byteval",u_tree_int(256));
 UExcHandler handler; if(U_TRY(handler)==0){u_Payload____unpack____Tree(values);u_pop_handler(&handler);return 5;}
 return 0;
}'''
for opt in (False,True):
 c,errors,warnings=transpile(src.replace("    ", "\t"),run_optimizations=opt);assert not errors,errors
 with tempfile.TemporaryDirectory() as d:
  f=pathlib.Path(d)/'test.c';f.write_text(c+'\n'+harness)
  p=subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if opt else '-O0','-I',str(ROOT/'u2c/runtime'),str(f),'-lm','-o',d+'/test'],capture_output=True,text=True);assert p.returncode==0,p.stderr
  subprocess.run([d+'/test'],check=True,timeout=5)
 print('PASS nullable scalar serialization',opt,flush=True)
# Nested unresolved unions must fail closed, even in a function not called by main.
for ann in ('list[int | str]', 'dict[str, int | str]', 'list["int | str"]'):
 source=f'def read(values: {ann}) -> int:\n    return 42\n'
 try:convert(source,'nested-union',strict=True,advanced=True)
 except ValueError as exc:assert 'heterogeneous annotation' in str(exc),exc
 else:raise AssertionError('accepted unresolved nested union '+ann)
 print('PASS strict rejection',ann,flush=True)
