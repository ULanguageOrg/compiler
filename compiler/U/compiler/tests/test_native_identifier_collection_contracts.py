#!/usr/bin/env python3
"""Replay native identifier collection and real compiler consumer checks."""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path);args=parser.parse_args()
    root=Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix='u-native-identifier-collection-') as temp:
        out=args.output.resolve() if args.output else Path(temp)
        subprocess.run([sys.executable,str(root/'tools/audit_identifier_collection.py'),str(out/'identifier')],check=True)
        subprocess.run([sys.executable,str(root/'tools/audit_identifier_collection_consumer.py'),str(out/'consumer')],check=True)
if __name__=='__main__':main()
