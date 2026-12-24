#!/usr/bin/env python3
"""Explicit source text policy and real compiler consumer locale regression."""
import argparse
from pathlib import Path
import runpy
import sys
import tempfile

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',type=Path);a=p.parse_args()
 tool=Path(__file__).resolve().parents[2]/'tools/audit_compiler_text_io.py'
 with tempfile.TemporaryDirectory(prefix='u-compiler-text-') as directory:
  previous=sys.argv
  try:
   sys.argv=[str(tool),str(a.output.resolve() if a.output else Path(directory))]
   runpy.run_path(str(tool),run_name='__main__')
  finally:sys.argv=previous

if __name__=='__main__':main()
