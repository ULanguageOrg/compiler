"""Type and resource-rejection contracts for native exception boundaries."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT,convert,transpile
from test_native_literal_values import BASE
from u2c.linter import lint

valid=[
'd Item\nf read() -> Item +N\n\tr => none\nf run() -> Item +N\n\tr => read().py_catch_exception()\n',
'f run()\n\t"bad".py_raise_exception(105)\n',
]
for source in valid:
    errors,*_=lint(source);assert not errors,errors
invalid=[
'd Item\nf run(value: Item +N) -> Item +N\n\tr => value.py_catch_exception()\n',
'd Item\nf read() -> Item\n\tr => Item()\nf run() -> Item +N\n\tr => read().py_catch_exception()\n',
'f read() -> I\n\tr => 1\nf run() -> I\n\tr => read().py_catch_exception()\n',
'd Item\nf read() -> Item +N\n\tr => none\nf run() -> Item +N\n\tr => read().py_catch_exception(1)\n',
'f run()\n\t"bad".py_raise_exception(true)\n',
'f run()\n\t"bad".py_raise_exception(106)\n',
'f run()\n\t"bad".py_raise_exception(100)\n',
'f run(text: S +N)\n\ttext.py_raise_exception(101)\n',
'f run()\n\t(42).py_raise_exception(101)\n',
'f run()\n\t"bad".py_raise_exception()\n',
'f run()\n\t"bad".py_raise_exception(101,102)\n',
'f run() -> I\n\tvalue: S +N +M="x"\n\t(value != none && (value=none)==none) & r => value.length\n\tr => 0\n',
'f run() -> I\n\tvalue: S +N="x"\n\t((value != none) || true) & r => value.length\n\tr => 0\n',
]
for source in invalid:
    errors,*_=lint(source);assert errors,source
source=BASE+'''def read(text: str) -> Node | None:
    try:
        value=Literal(value=int(text,2))
        return value
    except Exception:
        return None
def run() -> int:
    return 42
'''
namespace={};exec(source,namespace);assert namespace['read']('1'*16385) is not None
u=convert(source,'native resource contract',strict=True,closed_model=True)
c,errors,_=transpile(u,run_optimizations=False);assert not errors,errors
harness=r'''
#include "generated.c"
int main(void){
 char *text=malloc(16386);memset(text,'1',16385);text[16385]=0;
 UExcHandler *outer=calloc(1,sizeof(*outer));outer->prev=u_current_handler;u_current_handler=outer;
 if(setjmp(outer->env)==0){(void)u_read__S(text);u_pop_handler(outer);fputs("representation rejection was swallowed\n",stderr);return 1;}
 u_pop_handler(outer);
 if(outer->code!=U_ERR_USER||strcmp(outer->message,"bootstrap integer digit limit exceeded")||u_current_handler!=NULL)return 2;
 puts("EXPECTED_REJECTION propagated");free(outer);free(text);return 0;
}
'''
with tempfile.TemporaryDirectory() as folder:
    folder=pathlib.Path(folder);(folder/'generated.c').write_text(c);(folder/'harness.c').write_text(harness)
    result=subprocess.run(['gcc','-std=gnu11','-O2','-Werror=int-conversion','-Werror=incompatible-pointer-types','-I',str(ROOT/'u2c/runtime'),str(folder/'harness.c'),'-lm','-o',str(folder/'native')],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    result=subprocess.run([str(folder/'native')],capture_output=True,text=True,timeout=10)
    assert result.returncode==0 and result.stdout.strip()=='EXPECTED_REJECTION propagated',(result.returncode,result.stdout,result.stderr)
print(json.dumps({'valid_type_contracts':len(valid),'invalid_type_contracts':len(invalid),
                  'explicit_native_resource_rejection':1,'resource_rejection_is_not_parser_coverage':True}))

