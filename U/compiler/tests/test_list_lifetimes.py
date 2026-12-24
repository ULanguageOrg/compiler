#!/usr/bin/env python3
"""Additional lifetime protocol proof; the fixed 56/698 suites are retained."""
import argparse
from pathlib import Path
import runpy
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    tool = Path(__file__).resolve().parents[2] / 'tools/audit_list_lifetimes.py'
    with tempfile.TemporaryDirectory(prefix='u-list-lifetimes-') as temp:
        previous = sys.argv
        try:
            sys.argv = [str(tool), str(args.output.resolve() if args.output else Path(temp))]
            runpy.run_path(str(tool), run_name='__main__')
        finally:
            sys.argv = previous


if __name__ == '__main__':
    main()
