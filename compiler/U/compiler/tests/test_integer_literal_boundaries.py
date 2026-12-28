#!/usr/bin/env python3
"""Literal width contracts at storage and function boundaries."""
import pathlib
import runpy
ROOT=pathlib.Path(__file__).resolve().parents[2]
if __name__=='__main__':
    rows=runpy.run_path(str(ROOT/'tools/audit_integer_semantics.py'))['literal_contracts']()
    print(f'{len(rows)} integer literal contracts: '+str(sum(r['expected']=='accepted' for r in rows))+' accepted, '+str(sum(r['expected']=='rejection' for r in rows))+' rejected')
