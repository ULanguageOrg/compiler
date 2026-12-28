"""Additional native sized-string regex contracts, outside the fixed 56/698."""
import argparse
from pathlib import Path
import runpy
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[2]
parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path);args=parser.parse_args()
with tempfile.TemporaryDirectory() as temporary:
    sys.argv=[str(ROOT/'tools/audit_sized_regex.py'),str(args.output or temporary)]
    runpy.run_path(str(ROOT/'tools/audit_sized_regex.py'),run_name='__main__')
