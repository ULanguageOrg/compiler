#!/usr/bin/env python3
"""JSON type/storage gates; native differential runs live in tools/audit_*.
"""
import pathlib
import runpy
import sys

ROOT=pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'compiler'))
from u2c.linter import lint

def main():
    api=runpy.run_path(str(ROOT/'tools/py2u.py'))
    audit=runpy.run_path(str(ROOT/'tools/audit_native_json_binding.py'))
    for name,source in audit['REJECTIONS'].items():
        try:
            u=api['convert_file'](source,strict=True,closed_model=True)
        except (ValueError,TypeError):continue
        errors,*_=lint(u);assert errors,(name,u)
    valid='f good() -> S\n\tjj: PyJson = "{}".py_json_loads(true)\n\tr => jj.py_json_dumps(true, false, "", false, ", ", ": ", true)\n'
    errors,*_=lint(valid);assert not errors,errors
    expressions=['I(jj)','R64(jj)','S(jj)','Tree.i(jj)','jj.value','jj.length','jj + 1','jj == jj',
                 'jj.py_json_kind_is("Invented")','jj.py_json_get(none)','jj.py_json_dumps()',
                 'jj.py_json_unknown()','jj.py_json_length(1)','jj.py_json_truth(true)']
    expressions+=['2147483648.py_json_indent()','2147483648.py_json_int()']
    for expression in expressions:
        source='f bad() -> Tree\n\tjj: PyJson = "{}".py_json_loads(true)\n\tr => '+expression+'\n'
        errors,*_=lint(source);assert errors,(expression,source)
    storage=[
      'f bad()\n\tjj: PyJson = "{}".py_json_loads(true)\n\tvalue: Tree = jj\n',
      'f bad()\n\tjj: PyJson = "{}".py_json_loads(true)\n\tvalue: [Tree] = [jj]\n',
      'f bad()\n\tjj: PyJson = none\n',
      'f bad()\n\tjj: PyJson +N = none\n\tjj.py_json_truth()\n',
      'd PyJson\n\tx: I\n',
      'f bad()\n\tjj: PyJson = "{}".py_json_loads(true)\n\tlog(jj)\n',
    ]
    for source in storage:
        errors,*_=lint(source);assert errors,source
    # Python boolean formatting uses Python spelling and one condition read.
    u=api['convert_file']('def f(v: bool)->str:\n return str(v)\n',strict=True,closed_model=True)
    assert '"True"' in u and '"False"' in u
    print(f'JSON contracts: 1 valid U contract, {len(expressions)+len(storage)} invalid U contracts, {len(audit["REJECTIONS"])} rejected Python programs, boolean formatting passed')

if __name__=='__main__':main()
