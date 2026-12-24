"""Compare a narrow, typed Python subset against actual native U execution."""
import sys, pathlib, runpy, tempfile, subprocess, os
ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from u2c.codegen.generator import transpile
convert=runpy.run_path(str(ROOT.parent/'tools/py2u.py'))['convert_file']
CASES={
 'floor signed': 'def quotient(aa: int, bb: int) -> int:\n    return aa // bb\n\ndef run() -> int:\n    return quotient(-7, 3) * 100 + quotient(7, -3) * 10 + quotient(-7,-3)\n',
 'precedence and bitwise': 'def run() -> int:\n    return (2 + 3) * 4 + (7 & 3) + (2 << 3)\n',
 'list index': 'def get(aa: list[int], ii: int) -> int:\n    return aa[ii]\n\ndef run() -> int:\n    return get([10, 20, 30], 0) + get([10,20,30], -1)\n',
 'list concatenate': 'def run() -> int:\n    aa = [1, 2]\n    bb = [3, 4]\n    cc = aa + bb\n    return cc[2]\n',
 'integer conversion': 'def run() -> int:\n    return int(-7 / 3)\n',
 'signed modulo': 'def run() -> int:\n    return (-7 % 3) * 10 + (7 % -3)\n',
 'short name collision': 'def run() -> int:\n    m = 12\n    mm = 30\n    return m + mm\n',
 'short function name': 'def g(aa: int) -> int:\n    return aa + 1\n\ndef run() -> int:\n    return g(41)\n',
 'if else mutation': 'def run() -> int:\n    aa = 1\n    if aa == 1:\n        aa = 42\n    else:\n        aa = 99\n    return aa\n',
 'while beyond 10000': 'def run() -> int:\n    aa = 0\n    while aa < 10001:\n        aa += 1\n    return aa\n',
 'while zero': 'def run() -> int:\n    aa = 10\n    while aa < 0:\n        aa += 1\n    return aa\n',
 'empty range': 'def run() -> int:\n    return len(range(5, 2))\n',
 'constructor body and default': 'class Counter:\n    def __init__(self, start: int, delta: int = 2):\n        self.value = start + delta\n\ndef run() -> int:\n    cc = Counter(40)\n    return cc.value\n',
 'constructor named default': 'class Counter:\n    def __init__(self, start: int, delta: int = 2, extra: int = 99):\n        self.value = start + delta + extra\n\ndef run() -> int:\n    cc = Counter(39, extra=1)\n    return cc.value\n',
 'any generator short circuit': 'def run() -> int:\n    return 42 if any(xx == 0 or 1 // xx > 0 for xx in [0,2]) else 0\n',
 'required dataclass field': 'from dataclasses import dataclass\n@dataclass\nclass Pair:\n    first: int\n    second: int\n\ndef run() -> int:\n    pp = Pair(20, 22)\n    return pp.first + pp.second\n',
 'map subscript': 'def get(mm: dict[str, int]) -> int:\n    return mm["two"]\n\ndef run() -> int:\n    return get({"two": 42})\n',
}
assert os.getenv('U_FORCE_CODEGEN')!='1' and os.getenv('U_TRANSPILED')!='1'
failed=0
for name,source in CASES.items():
    try:
        ns={};exec(source,ns);expected=ns['run']();u=convert(source,name)
        for opt in (False,True):
            c,errors,warnings=transpile(u,run_optimizations=opt)
            assert not errors, (u, errors)
            with tempfile.TemporaryDirectory() as d:
                f=pathlib.Path(d)/'test.c';f.write_text(c+'\n#include <stdio.h>\nint main(void){printf("%d\\n",u_run());return 0;}\n')
                subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if opt else '-O0','-I',str(ROOT/'u2c/runtime'),str(f),'-lm','-o',d+'/test'],check=True,capture_output=True,timeout=30)
                out=subprocess.check_output([d+'/test'],text=True,timeout=5)
                assert int(out)==expected,(out,expected)
            print('PASS',name,'optimized' if opt else 'unoptimized',flush=True)
    except Exception as e:
        failed+=1;print('FAIL',name,repr(e),getattr(e,'stderr',b'')[-2000:],flush=True)
# Contradictory Python annotations must be surfaced, not silently trusted.
u=convert('def location(at: int) -> int:\n    return at.line\n')
assert 'at: Tree' in u and 'PY2U REVIEW' in u, u
print('PASS conflicting annotation reported',flush=True)
for source in ('def run():\n    return id([])\n', 'def run():\n    return [a+b for a in [1] for b in [2]]\n', 'def run():\n    return 1 < 2 < 3\n'):
    try:
        convert(source, strict=True)
    except ValueError:
        print('PASS strict rejection',flush=True)
    else:
        failed += 1; print('FAIL strict rejection',source,flush=True)
sys.exit(bool(failed))
