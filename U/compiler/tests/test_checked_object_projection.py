"""Native checked optional-object projection: one evaluation, typed result, null trap."""
import json
import pathlib
import resource
import signal
import subprocess
import sys
import tempfile
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT,run_native,transpile
from u2c.linter import lint
BASE='d Item\n\tvalue: I = 42\n'
CASES={
'present object projects to its own type':BASE+'f run() -> I\n\titem: Item+N = Item()\n\tr => item.py_require_present().value\n',
'projection does not shadow receiver variable':BASE+'f run() -> I\n\t_u_present_1: Item+N = Item()\n\tr => _u_present_1.py_require_present().value\n',
'projection evaluates a call once':BASE+'''d Counter
	calls: I+M = 0
f take(state: Counter+R+M) -> Item+N
	state << {calls: state.calls+1}
	r => Item(state.calls+40)
f run() -> I
	state: Counter+R+M = Counter()
	item = take(state).py_require_present()
	r => item.value+state.calls
''',
}
REJECT={
'nonnull receiver':BASE+'f run(item: Item) -> I\n\tr => item.py_require_present().value',
'scalar receiver':'f run(item: I+N) -> I\n\tr => item.py_require_present()',
'argument to projection':BASE+'f run(item: Item+N) -> I\n\tr => item.py_require_present(1).value',
}
if __name__=='__main__':
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    results=[]
    for label,source in CASES.items():
        try:run_native(label,source,42);results.append({'case':label,'status':'PASS'})
        except Exception as exc:
            results.append({'case':label,'status':'FAIL','detail':repr(exc),'stderr':str(getattr(exc,'stderr',''))[-2500:]})
    for label,source in REJECT.items():
        errors,*_=lint(source)
        ok=any('py_require_present requires' in error for error in errors)
        results.append({'case':label,'status':'EXPECTED_REJECTION' if ok else 'FAIL','errors':errors})
    for optimized in (False,True):
        label='null payload traps '+str(optimized)
        try:
            source=BASE+'f run() -> I\n\titem: Item+N = none\n\tr => item.py_require_present().value\n'
            c,errors,_=transpile(source,run_optimizations=optimized);assert not errors,errors
            with tempfile.TemporaryDirectory() as tmp:
                tmp=pathlib.Path(tmp);(tmp/'generated.c').write_text(c)
                (tmp/'harness.c').write_text('#include "generated.c"\nint main(void){return u_run();}\n')
                subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if optimized else '-O0','-I',str(ROOT/'u2c/runtime'),str(tmp/'harness.c'),'-lm','-o',str(tmp/'native')],capture_output=True,check=True,timeout=60)
                result=subprocess.run([str(tmp/'native')],cwd=tmp,capture_output=True,text=True,timeout=10)
                assert result.returncode==-signal.SIGABRT,(result.returncode,result.stderr)
                assert 'missing tagged object payload' in result.stderr,result.stderr
            results.append({'case':label,'status':'EXPECTED_TRAP'})
        except Exception as exc:results.append({'case':label,'status':'FAIL','detail':repr(exc),'stderr':str(getattr(exc,'stderr',''))[-2500:]})
    for row in results:print(json.dumps(row),flush=True)
    sys.exit(any(r['status']=='FAIL' for r in results))
