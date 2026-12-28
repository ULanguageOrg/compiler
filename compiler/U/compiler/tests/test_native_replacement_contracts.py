#!/usr/bin/env python3
"""Read-only replacement policy preserves opaque types and capability gates."""
import pathlib
import runpy
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'compiler'))
from u2c.linter import lint


def main():
    api = runpy.run_path(str(ROOT / 'tools/py2u.py'))
    good = '''def read(path: str) -> str:
    return open(path, encoding='utf-8', errors='replace').read()

def scoped(path: str) -> str:
    with open(path, encoding='utf-8', errors='replace') as file:
        return file.read()
'''
    u, manifest = api['convert_modules']({'entry': good}, 'entry', strict=True, closed_model=True)
    assert 'py_file_read_path_replace' in u and 'py_file_open_replace' in u
    assert not manifest['unresolved_imports'] and 'PY2U REVIEW' not in u
    assert all(row['errors'] == 'replace' and row['mode'] == 'r'
               for row in manifest['native_files']['entry'])
    errors, *_ = lint(u)
    assert not errors, errors

    bad_python = [
        good.replace("errors='replace'", "errors='ignore'"),
        good.replace("errors='replace'", "errors='surrogateescape'"),
        good.replace("errors='replace'", 'errors=path'),
        good.replace("encoding='utf-8'", "encoding='latin-1'"),
        good.replace("encoding='utf-8', ", ''),
        good.replace("open(path,", "open(path, 'w',"),
        good.replace("open(path,", "open(path, 'a',"),
        good.replace("open(path,", "open(path, 'x',"),
        good.replace("open(path,", "open(path, 'rb',"),
        good.replace("open(path,", "open(path, 'r+',"),
        'def bad(path:str)->str:\n    return path.py_file_read_path_replace("r",0)\n',
        'def bad(path:str):\n    return getattr(path,"py_file_open_replace")\n',
        'open = str\n' + good,
        'def bad(path:str):\n    fn = open\n    return fn(path,encoding="utf8",errors="replace")\n',
        good.replace('file.read()', 'file.read(1)'),
        good.replace('file.read()', 'file.readline()'),
        good.replace('return file.read()', 'return file.read'),
    ]
    for source in bad_python:
        try:
            rejected_u, _ = api['convert_modules']({'entry': source}, 'entry', strict=True, closed_model=True)
        except ValueError:
            continue
        errors, *_ = lint(rejected_u)
        assert errors, source

    valid_u = [
        'f+C(FileRead) good(pp: S) -> S\n\tr => pp.py_file_read_path_replace("r",0)\n',
        'f+C(FileRead) good(pp: S) -> S\n\tpp.py_file_open_replace("r",0).py_scope((file: PyTextFile) => (r => file.py_file_read()))\n',
    ]
    for source in valid_u:
        errors, *_ = lint(source)
        assert not errors, errors
    bad_u = [
        'f pure(pp: S) -> S\n\tr => pp.py_file_read_path_replace("r",0)\n',
        'f pure(pp: S) -> PyTextFile\n\tr => pp.py_file_open_replace("r",0)\n',
        'z f+C(FileRead) bad(pp: S) -> S\n\tr => pp.py_file_read_path_replace("r",0)\n',
        'f+C(FileWrite) bad(pp: S) -> S\n\tr => pp.py_file_read_path_replace("r",0)\n',
        'f+C(allowed,FileRead) bad(allowed: S, other: S) -> S\n\tr => other.py_file_read_path_replace("r",0)\n',
        'f py_file_read_path_replace() -> S\n\tr => "local"\nf pure(pp: S) -> S\n\tr => pp.py_file_read_path_replace("r",0)\n',
    ]
    for operation in ('py_file_open_replace', 'py_file_read_path_replace'):
        for receiver, args in [('pp', ''), ('pp', '"r"'), ('pp', '"r",0,1'),
                               ('pp', '1,0'), ('pp', '"r",true'), ('number', '"r",0')]:
            bad_u.append(f'f+C(FileRead,FileWrite) bad(pp: S, number: I)\n\t{receiver}.{operation}({args})\n')
    for source in bad_u:
        errors, *_ = lint(source)
        assert errors, source
    print(f'replacement contracts: {len(bad_python)} rejected Python programs, '
          f'{len(bad_u)} rejected U contracts, {len(valid_u)} valid U contracts; '
          'strict whole-program conversion retains both production readers')


if __name__ == '__main__':
    main()
