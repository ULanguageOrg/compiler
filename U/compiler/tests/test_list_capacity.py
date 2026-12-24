#!/usr/bin/env python3
"""Native regression for wide list hints and real typed-list operations."""
import argparse
import pathlib
import runpy
import sys
import tempfile

ROOT=pathlib.Path(__file__).resolve().parents[2]


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',type=pathlib.Path);args=p.parse_args()
    temporary=None
    if args.output is None:
        temporary=tempfile.TemporaryDirectory(prefix='u-list-capacity-');output=pathlib.Path(temporary.name)
    else:output=args.output.resolve()
    tool=ROOT/'tools/audit_list_capacity.py';api=runpy.run_path(str(tool))
    previous=sys.argv
    try:
        sys.argv=[str(tool),str(output/'normal')];api['main']()
        sys.argv=[str(tool),str(output/'sanitized'),'--sanitize'];api['main']()
    finally:
        sys.argv=previous
        if temporary is not None:temporary.cleanup()


if __name__=='__main__':main()
