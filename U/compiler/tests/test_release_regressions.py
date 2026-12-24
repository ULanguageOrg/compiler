"""Native regression checks for restored normal compilation, without force mode."""
import os
import sys
import subprocess
import tempfile
import shutil
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from u2c.codegen.generator import transpile

ROOT = Path(__file__).resolve().parents[1]
assert os.environ.get('U_FORCE_CODEGEN') != '1'
assert os.environ.get('U_TRANSPILED') != '1'

def run(name, src, expected):
    for optimize in (False, True):
        c, errors, warnings = transpile(src, run_optimizations=optimize)
        assert not errors, errors
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for h in (ROOT / 'u2c/runtime').glob('*.h'):
                shutil.copy(h, tmp / h.name)
            (tmp/'test.c').write_text(c + '\nint main(void){ return u_run(); }\n')
            subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types',str(tmp/'test.c'),'-o',str(tmp/'test'),'-lm'],check=True,capture_output=True,text=True,timeout=30)
            rc = subprocess.run([str(tmp/'test')],timeout=10).returncode
            assert rc == expected, (name, optimize, expected, rc)
        print('PASS', name, 'optimized' if optimize else 'unoptimized')

if __name__ == '__main__':
    run('named function arguments out of order', 'f pick(xx: I, yy: I = 7, zz: I = 8) -> I\n\tr => xx + yy * 10 + zz\nf run() -> I\n\tr => pick(1, zz: 2, yy: 3)', 33)
    run('named constructor arguments out of order', 'd Thing\n\txx: I = 0\n\tyy: I = 0\nf run() -> I\n\tobj: Thing = Thing(yy: 7, xx: 9)\n\tr => obj.xx * 10 + obj.yy', 97)
    run('default named argument', 'f pick(xx: I, yy: I = 7, zz: I = 8) -> I\n\tr => xx + yy * 10 + zz\nf run() -> I\n\tr => pick(1, zz: 2)', 73)
    run('typed list length and access', 'f run() -> I\n\txx = [10, 20, 30]\n\tr => xx.length + (xx[2] | 0)', 23)
