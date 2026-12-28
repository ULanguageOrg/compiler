"""Ensure diagnostic-only unresolved imports cannot become release builds."""
import pathlib,runpy,sys
ROOT=pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'compiler'))
from u2c.linter import lint
api=runpy.run_path(str(ROOT/'tools/py2u.py'))
source={'main':'def run() -> int:\n    import copy as cp\n    return cp.deepcopy(42)\n'}
for options in ({'strict':True},{'strict':False},{'strict':True,'diagnostic_imports':True}):
    try:api['convert_modules'](source,'main',**options)
    except Exception as exc:print('PASS rejects',options,type(exc).__name__)
    else:raise AssertionError('unsafe linker accepted '+repr(options))
u,manifest=api['convert_modules'](source,'main',strict=False,diagnostic_imports=True)
assert len(manifest['unresolved_imports'])==1 and 'import copy as cp' in manifest['unresolved_imports'][0]
assert 'PY2U REVIEW:' in u and 'py_unresolved_nested_import()' in u
errors,*_=lint(u,'diagnostic.u');assert errors, 'diagnostic translation must not lint cleanly'
print('PASS diagnostic import is visible and rejected by lint')
