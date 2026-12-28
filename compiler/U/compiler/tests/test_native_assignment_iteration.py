"""Regression tests for nullable field assignments and single-evaluation iteration.
The compiler's emitted C is saved unmodified. The separate harness includes it.
"""
import pathlib,subprocess,sys,tempfile
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from u2c.codegen.generator import transpile
CASES={
'nullable fields external and method':('''d State
\tvalue: I+N+M = none
\tf set_value(vv: I)
\t\tt.value = vv
\tf reset_value()
\t\tt.value = none
f run() -> I
\tobj: State+M = State()
\tobj.value = 0
\tfirst = obj.value ?? 99
\tobj.set_value(42)
\tsecond = obj.value ?? 99
\tobj.reset_value()
\tr => first + second + (obj.value ?? 5)
''',47),
'bare nullable field assignment':('''d State
\tvalue: I+N+M = none
\tf set_value(vv: I)
\t\tvalue = vv
\tf reset_value()
\t\tvalue = none
f run() -> I
\tobj: State+M = State()
\tobj.set_value(0)
\tfirst = obj.value ?? 99
\tobj.reset_value()
\tr => first + (obj.value ?? 5)
''',5),
'computed list evaluated once':('''d State
\tcalls: I+M = 0
\tf provide() -> [I]
\t\tt.calls += 1
\t\tr => [10,20,30]
f run() -> I
\tobj: State+M = State()
\ttotal: I+M = 0
\tobj.provide().on(vv => total += vv)
\tr => total + obj.calls * 100
''',160),
}
for name,(source,expected) in CASES.items():
 for opt in (False,True):
  c,e,w=transpile(source,run_optimizations=opt);assert not e,(name,e)
  with tempfile.TemporaryDirectory() as tmp:
   p=pathlib.Path(tmp);(p/'emitted.c').write_text(c);(p/'harness.c').write_text('#include "emitted.c"\n#include <stdio.h>\nint main(void){printf("%d\\n",u_run());return 0;}\n')
   rr=subprocess.run(['gcc','-Werror=int-conversion','-Werror=incompatible-pointer-types','-I'+str(ROOT/'u2c/runtime'),'-O'+('2' if opt else '0'),str(p/'harness.c'),'-o',str(p/'test'),'-lm'],capture_output=True,text=True,timeout=30);assert rr.returncode==0,(name,rr.stderr)
   rr=subprocess.run([str(p/'test')],capture_output=True,text=True,timeout=5);assert rr.returncode==0 and rr.stdout.strip()==str(expected),(name,rr)
  print('PASS',name,opt,flush=True)
