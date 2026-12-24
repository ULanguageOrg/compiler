#!/usr/bin/env python3
"""Additional Flat protocol checks; the fixed 56/698 baseline is separate."""
import argparse
from pathlib import Path
import runpy
import sys
import tempfile


def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--output',type=Path);a=ap.parse_args()
    tool=Path(__file__).resolve().parents[2]/'tools/audit_flat_storage.py'
    with tempfile.TemporaryDirectory(prefix='u-flat-storage-') as tmp:
        previous=sys.argv
        try:
            sys.argv=[str(tool),str(a.output.resolve() if a.output else Path(tmp))]
            runpy.run_path(str(tool),run_name='__main__')
        finally:sys.argv=previous


if __name__=='__main__':main()
