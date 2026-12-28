#!/usr/bin/env python3
"""Checked OS import identity, input transfers, effects and refusal gates."""
import pathlib
import runpy
import sys

ROOT=pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'compiler'))
from u2c.linter import lint


def main():
    api=runpy.run_path(str(ROOT/'tools/py2u.py'))
    valid=[
        'import os\ndef run(path:str)->str:\n    return os.path.normpath(path)\n',
        'from os.path import dirname as parent\ndef run(path:str)->str:\n    return parent(path)\n',
        'from os import path as p\ndef run(path:str)->str:\n    return p.join(path,"file")\n',
        'def run(path:str)->str:\n    unused=42\n    import os as local\n    return local.path.basename(path)\n',
        'import os\ndef run(path:str)->str:\n    return os.path.splitext(path)[1]\n',
        'import os\ndef run(path:str)->str:\n    stem, ext=os.path.splitext(path)\n    return os.path.join(stem,ext)\n',
        'import os\ndef run(path:str, choose:bool)->str:\n    if choose:\n        import os as local\n    else:\n        import os as local\n    return local.path.normpath(path)\n',
        'import os\nSEP=os.sep\ndef run(path:str)->str:\n    return os.path.join(path,SEP,"file")\n',
        'import os\ndef run()->str|None:\n    return os.environ.get("U_OS_TEST_MISSING",None)\n',
        'import os\ndef run(path:str)->str:\n    local=path+"/one"\n    local=path+"/two"\n    return os.path.normpath(local)\n',
        'import os\ndef run(path:str)->str:\n    return os.path.basename(path)\ndef caller()->str:\n    return run("/safe/path")\n',
    ]
    for source in valid:
        u,manifest=api['convert_modules']({'entry':source},'entry',strict=True,closed_model=True)
        errors,*_=lint(u);assert not errors,(source,errors)
        assert not manifest['unresolved_imports'] and 'PY2U REVIEW' not in u
        assert manifest['native_os']['entry']['module_object_emulated'] is False
    bad=[
        'import os\ndef run():\n    return os\n',
        'import os\ndef run():\n    return os.path\n',
        'import os\ndef run():\n    return os.environ\n',
        'import os\ndef run():\n    return os.path.join\n',
        'import os\ndef run():\n    return getattr(os,"path")\n',
        'import os\ndef run():\n    return os.system("echo placeholder")\n',
        'import os\ndef run(path:str):\n    return os.stat(path)\n',
        'from os.path import unknown\ndef run():\n    return unknown("a")\n',
        'from os import *\ndef run():\n    return getcwd()\n',
        'import os\nos=42\ndef run():\n    return os.path.basename("a")\n',
        'import os\ndef os():\n    return "bad"\n',
        'def run(path:str):\n    import os\n    os=path\n    return os.path.basename(path)\n',
        'def run(os:str):\n    import os\n    return os.path.basename(os)\n',
        'import os as same\nimport json as same\ndef run():\n    return same.path.basename("a")\n',
        'def run(path:str):\n    result=os.path.basename(path)\n    import os\n    return result\n',
        'def run(path:str, choose:bool):\n    if choose:\n        import os\n    return os.path.basename(path)\n',
        'def run(path:str):\n    for item in []:\n        import os\n    return os.path.basename(path)\n',
        'import os\ndef run(path:str):\n    os.path.join = path\n',
        'import os\ndef run(path:str):\n    del os.path\n',
        'def run(path:str):\n    return path.py_os_normpath()\n',
        'def run(path:str):\n    return getattr(path,"py_os_normpath")\n',
        'class UPyOsNames:\n    pass\n',
        'import os\ndef run(path:str):\n    return os.listdir(1)\n',
        'import os\ndef run(path:str):\n    return os.path.join(*[path])\n',
        'import os\ndef run(path:str, mode:int):\n    os.chmod(path,mode)\n',
        'import os\ndef run(path:str):\n    os.chmod(path,1099511627776)\n',
        'import os\ndef run(path:str):\n    os.chmod(path,False)\n',
        'import os\ndef run(path:str):\n    os.chmod(path,384,follow_symlinks=False)\n',
        'import os\ndef run(path:str, existing:bool):\n    os.makedirs(path,exist_ok=existing)\n',
        'import os\ndef run(path:str):\n    return os.makedirs(path)\n',
        'import os\ndef run(path:str):\n    os.remove(path,dir_fd=1)\n',
        'import os\ndef run(path:str):\n    return os.path.realpath(path,strict=1)\n',
        'import os\ndef run(path:str, flag:bool):\n    return os.path.realpath(path,strict=flag)\n',
        'import os\ndef run(path:str):\n    return os.environ.get(path,42)\n',
        'import os\ndef run(path:str):\n    return os.environ[path]\n',
        'import os\ndef run(path:str):\n    os.environ[path]="changed"\n',
        'import os\ndef run()->str:\n    return os.path.basename("a\\0b")\n',
        'import os\ndef run()->str:\n    return os.path.basename("a\\ud800b")\n',
        'import os\ndef run()->str:\n    return os.path.basename(chr(0))\n',
        'import os\ndef run(value:int)->str:\n    return os.path.basename(chr(value))\n',
        'import os\ndef run(path:str)->str:\n    return os.path.basename(path)\ndef caller()->str:\n    return run(chr(0))\n',
        'import os\ndef run(path:str="a\\0b")->str:\n    return os.path.basename(path)\n',
        'import os\ndef run(path:str)->str:\n    return os.path.basename(path)\ncallback=run\n',
        'import os\ndef run(path:str)->str:\n    path=chr(0)\n    return os.path.basename(path)\n',
        'import os\ndef run(paths:list[str])->str:\n    paths[0]=chr(0)\n    return os.path.basename(paths[0])\n',
        'import os\ndef run(paths:list[str])->str:\n    peer=paths\n    peer.append(chr(0))\n    return os.path.basename(paths[0])\n',
        'import os\ndef run(paths:list[str])->str:\n    paths.append(chr(0))\n    return os.path.basename(paths[0])\n',
        'import os\ndef run(number:int)->str:\n    return os.path.basename(f"{number:c}")\n',
        'import os\ndef run(path:str):\n    return (lambda path: os.path.basename(path))(chr(0))\n',
        'import os\ndef run(path:str):\n    return [os.path.basename(item) for item in [chr(0)]]\n',
        'import os\ndef run(path:str):\n    return (lambda os: os.path.basename(path))(42)\n',
    ]
    for source in bad:
        try:
            u,_=api['convert_modules']({'entry':source},'entry',strict=True,closed_model=True)
        except (ValueError,TypeError):continue
        errors,*_=lint(u);assert errors,source
    good_u=[
        'f pure(path: S) -> S\n\tr => path.py_os_normpath()\n',
        'f+C(FileRead) read(path: S) -> L\n\tr => path.py_os_exists()\n',
        'f+C(FileRead) cwd() -> S\n\tr => "".py_os_getcwd()\n',
        'f+C(FileWrite) write(path: S)\n\tpath.py_os_chmod(384)\n',
    ]
    for source in good_u:
        errors,*_=lint(source);assert not errors,(source,errors)
    bad_u=[
        'f pure(path: S) -> L\n\tr => path.py_os_exists()\n',
        'f+C(FileWrite) wrong(path: S) -> L\n\tr => path.py_os_exists()\n',
        'z f pure(path: S) -> S\n\tr => path.py_os_normpath()\n',
        'z f+C(FileRead) wrong(path: S) -> L\n\tr => path.py_os_isfile()\n',
        'f+C(allowed,FileRead) wrong(allowed: S, other: S) -> L\n\tr => other.py_os_exists()\n',
        'f py_os_exists() -> L\n\tr => true\nf pure(path: S) -> L\n\tr => path.py_os_exists()\n',
        'f+C(FileRead) wrong(path: S +N) -> L\n\tr => path.py_os_exists()\n',
        'f+C(FileRead) wrong(path: I) -> L\n\tr => path.py_os_exists()\n',
        'f+C(FileRead) wrong(path: S) -> S\n\tr => path.py_os_getcwd()\n',
        'f+C(FileRead) wrong(path: S) -> S\n\tr => path.py_os_realpath(1)\n',
        'f+C(FileWrite) wrong(path: S, mode: I64)\n\tpath.py_os_chmod(mode)\n',
        'f+C(FileRead) wrong(path: S) -> S\n\tr => path.py_os_unknown()\n',
        'f pure() -> S\n\tr => "a\\0b".py_os_normpath()\n',
        'd UPyOsNames\n\tvalue: I\n',
    ]
    for name in ['py_os_exists','py_os_normpath','py_os_env_get','py_os_listdir']:
        bad_u.append(f'f+C(FileRead) wrong(path: S)\n\tpath.{name}(1)\n')
    for source in bad_u:
        errors,*_=lint(source);assert errors,source
    print(f'OS contracts: {len(valid)} valid Python programs, {len(bad)} rejected Python programs, '
          f'{len(good_u)} valid U contracts, {len(bad_u)} rejected U contracts')


if __name__=='__main__':main()
