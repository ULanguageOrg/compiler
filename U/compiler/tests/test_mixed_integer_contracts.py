#!/usr/bin/env python3
"""Execute the signed-literal regression and modular mixed-width contract."""
import pathlib
import runpy
import sys
import tempfile
import subprocess
ROOT=pathlib.Path(__file__).resolve().parents[2]
if __name__=='__main__':
    with tempfile.TemporaryDirectory() as directory:
        p=subprocess.run([sys.executable,str(ROOT/'tools/audit_mixed_integer_semantics.py'),directory,'--smoke'],capture_output=True,text=True,timeout=120)
        assert p.returncode==0,p.stdout+p.stderr
        print(p.stdout)
