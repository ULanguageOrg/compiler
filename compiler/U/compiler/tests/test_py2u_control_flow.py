"""Differential checks for mechanically lowered structured Python loops."""
import pathlib, runpy, subprocess, sys, tempfile
ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from u2c.codegen.generator import transpile
convert=runpy.run_path(str(ROOT.parent/'tools/py2u.py'))['convert_file']
CASES={
'while break continue': '''aa = 0
bb = 0
while aa < 10:
    aa += 1
    if aa == 3:
        continue
    if aa == 6:
        break
    bb += aa
else:
    bb = 99
return bb''',
'while natural else': '''aa = 0
bb = 0
while aa < 4:
    aa += 1
    if aa == 2:
        continue
    bb += aa
else:
    bb += 100
return bb''',
'while zero else': '''aa = 0
while aa < 0:
    break
else:
    aa = 42
return aa''',
'nested while': '''aa = 0
sum_ = 0
while aa < 4:
    aa += 1
    bb = 0
    while bb < 5:
        bb += 1
        if bb == 2:
            continue
        if bb == 4:
            break
        sum_ += bb
    if aa == 2:
        continue
    sum_ += 10
return sum_''',
'nested branch tail skipped': '''aa = 0
sum_ = 0
while aa < 5:
    aa += 1
    if aa < 4:
        if aa == 2:
            continue
        sum_ += 3
    else:
        break
    sum_ += 10
return sum_''',
'for list break': '''sum_ = 0
for val in [1, 2, 3, 4]:
    if val == 3:
        break
    sum_ += val
else:
    sum_ += 100
return sum_''',
'for range continue and else': '''sum_ = 0
for val in range(5):
    if val == 2:
        continue
    sum_ += val
else:
    sum_ += 100
return sum_''',
'for empty range else': '''sum_ = 0
for val in range(0):
    break
else:
    sum_ = 42
return sum_''',
'inner else exits outer': '''aa = 0
sum_ = 0
while aa < 4:
    aa += 1
    bb = 0
    while bb < 0:
        bb += 1
    else:
        break
    sum_ += 10
return aa + sum_''',
'while return': '''aa = 0
while aa < 10:
    aa += 1
    if aa == 4:
        return aa * 10 + 2
return 99''',
'for return': '''for val in [1, 2, 3, 4]:
    if val == 3:
        return val * 14
return 99''',
'nested return skips outer tail': '''aa = 0
sum_ = 0
while aa < 3:
    aa += 1
    bb = 0
    while bb < 4:
        bb += 1
        if aa == 2 and bb == 3:
            return sum_ + 42
    sum_ += 1
return 99''',
'no early return': '''for val in [1, 2, 3]:
    if val == 4:
        return 99
else:
    return 42
return 0''',
'early return suppresses else': '''for val in [1, 2, 3]:
    if val == 2:
        return 42
else:
    return 99
return 0''',
'return zero is not no-return': '''aa = 0
while aa < 1:
    return 0
return 99'''

}
CASES.update({
'null continue branch mutation keeps one branch':'''value: int | None=None
rounds=0
total=0
while rounds<3:
    rounds+=1
    if value is None:
        value=40
        continue
    total+=value
    value=None
return total+2''',
'null break guard retains following presence proof':'''value: int | None=41
total=0
while True:
    if value is None:
        break
    total+=value
    value=None
return total+1''',
'null continue in nested loop else suppresses outer tail':'''value: int | None=None
seen=0
total=0
for outer in range(2):
    for inner in range(0):
        total+=99
    else:
        if value is None:
            value=41
            continue
        seen+=1
    total+=41
return total+seen''',
'nonnull continue guard keeps null fallthrough branch':'''value: int | None=1
rounds=0
total=0
while rounds<2:
    rounds+=1
    if value is not None:
        value=None
        continue
    total+=42
    value=1
return total''',
})
failed=0
for name,body in CASES.items():
    source='def run() -> int:\n'+''.join('    '+line+'\n' for line in body.splitlines())
    try:
        ns={};exec(source,ns);expected=ns['run']();u=convert(source,name,strict=True)
        for opt in (False,True):
            c,errors,warnings=transpile(u,run_optimizations=opt)
            assert not errors,(u,errors)
            with tempfile.TemporaryDirectory() as d:
                f=pathlib.Path(d)/'test.c';f.write_text(c+'\n#include <stdio.h>\nint main(void){printf("%d\\n",u_run());return 0;}\n')
                subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if opt else '-O0','-I',str(ROOT/'u2c/runtime'),str(f),'-lm','-o',d+'/test'],check=True,capture_output=True,timeout=30)
                out=subprocess.check_output([d+'/test'],text=True,timeout=5)
                assert int(out)==expected,(out,expected,u)
            print('PASS',name,'optimized' if opt else 'unoptimized',flush=True)
    except Exception as e:
        failed+=1;print('FAIL',name,repr(e),getattr(e,'stderr',b'')[-2000:],flush=True)
for source in (
    'def run() -> int:\n    for val in [1, 2]:\n        break\n    return val\n',
    'def run():\n    while True:\n        return 42\n',
    'def run() -> int:\n    while True:\n        try:\n            break\n        finally:\n            print(42)\n    return 1\n',
):
    try:
        convert(source, strict=True)
    except ValueError:
        print('PASS strict rejection',flush=True)
    else:
        failed += 1; print('FAIL strict rejection',source,flush=True)
# Return slots for typed reference values and nullable scalars. Check both
# the early-return path and the ordinary fall-through path against Python.
REFERENCE_RETURNS = [
    ('nullable', 'from typing import Optional\ndef pick(aa: int) -> Optional[int]:\n    while aa > 0:\n        return 0\n    return None\n', 'int32_t* v=u_pick__I(1); if(!v || *v!=0 || u_pick__I(0)!=NULL) return 1;'),
    ('list', 'def pick(aa: int) -> list[str]:\n    while aa > 0:\n        return ["abc"]\n    return []\n', 'UList_char_ptr* v=u_pick__I(1); if(v->_slab.count!=1 || strcmp(u_list_get_char_ptr(v,1),"abc") || u_pick__I(0)->_slab.count!=0) return 1;'),
    ('class', 'class Pair:\n    def __init__(self, value: int):\n        self.value = value\ndef pick(aa: int) -> Pair:\n    while aa > 0:\n        return Pair(42)\n    return Pair(1)\n', 'if(u_pick__I(1)->value!=42 || u_pick__I(0)->value!=1) return 1;'),
]
for name,source,body in REFERENCE_RETURNS:
    try:
        u=convert(source,name,strict=True)
        for opt in (False,True):
            c,errors,warnings=transpile(u,run_optimizations=opt); assert not errors,errors
            with tempfile.TemporaryDirectory() as d:
                f=pathlib.Path(d)/'test.c';f.write_text(c+'\nint main(void){'+body+'return 0;}\n')
                subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if opt else '-O0','-I',str(ROOT/'u2c/runtime'),str(f),'-lm','-o',d+'/test'],check=True,capture_output=True,timeout=30)
                subprocess.run([d+'/test'],check=True,timeout=5)
            print('PASS typed loop return',name,'optimized' if opt else 'unoptimized',flush=True)
    except Exception as e:
        failed+=1;print('FAIL typed loop return',name,repr(e),getattr(e,'stderr',b'')[-2000:],flush=True)
sys.exit(bool(failed))
