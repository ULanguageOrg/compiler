#!/usr/bin/env python3
"""Exact opaque file typing and unsupported Python I/O refusal."""
import pathlib
import runpy
import sys
ROOT=pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'compiler'))
from u2c.linter import lint

def main():
    api=runpy.run_path(str(ROOT/'tools/py2u.py'))
    audit=runpy.run_path(str(ROOT/'tools/audit_native_files.py'))
    rejected=audit['reject_checks'](api)
    good='f+C(FileRead) good(pp: S) -> S\n\tpp.py_file_open("r", 0).py_scope((file: PyTextFile) => (r => file.py_file_read()))\n'
    errors,*_=lint(good);assert not errors,errors
    expressions=['file.value','file.length','file == file','file+1','Tree.i(file)','I(file)','S(file)',
                 'file.py_file_unknown()','file.py_file_read(1)','file.py_file_write(1)',
                 'file.py_file_closed(true)','file.py_json_load_file(1)',
                 'file.py_json_dumps(true,false,"",false,",",":",true)']
    for expression in expressions:
        source='f bad(file: PyTextFile) -> Tree\n\tr => '+expression+'\n'
        errors,*_=lint(source);assert errors,expression
    storage=['f bad(file: PyTextFile)\n\tvalue: Tree = file\n',
             'f bad(file: PyTextFile)\n\tvalue: PyJson = file\n',
             'f bad(file: PyTextFile)\n\tvalue: [Tree] = [file]\n',
             'f bad()\n\tvalue: PyTextFile = none\n',
             'f bad(value: PyTextFile +N)\n\tvalue.py_file_read()\n',
             'd PyTextFile\n\tvalue: I\n',
             'd UPyTextFile\n\tvalue: I\n',
             'f bad(value: PyJson)\n\tvalue.py_json_dump_file(none,true,false,"",false,",",":",true)\n']
    storage += ['f pure(pp: S) -> S\n\tr => pp.py_file_read_path("r",0)\n',
                'f+C(FileRead) wrong(pp: S)\n\tpp.py_file_open("w",0)\n',
                'z f+C(FileRead) impure(pp: S) -> S\n\tr => pp.py_file_read_path("r",0)\n']
    storage += ['f py_file_read() -> S\n\tr => "local"\nf masked(file: PyTextFile) -> S\n\tr => file.py_file_read()\n',
                'f pure(file: PyTextFile) -> PyJson\n\tr => file.py_json_load_file(true)\n',
                'f+C(FileRead) wrong(value: PyJson, file: PyTextFile)\n\tvalue.py_json_dump_file(file,true,false,"",false,",",":",true)\n']
    storage += ['f+C(allowed,FileRead) wrong(allowed: PyTextFile, other: PyTextFile) -> S\n\tr => other.py_file_read()\n']
    storage += ['f+C(allowed,FileRead,FileWrite) wrong(allowed: PyTextFile, other: PyTextFile)\n\tother.py_scope(() => (1))\n']
    for source in storage:
        errors,*_=lint(source);assert errors,source
    print(f'file contracts: {len(rejected)} rejected Python programs, {len(expressions)+len(storage)} rejected U contracts, one valid U scope')

if __name__=='__main__':main()
