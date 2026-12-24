"""Closed declaration-package relative imports and transitive re-exports."""
import pathlib
import sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import link,run_native

CASES=[
('package relative imports stay inside package',{
 'main':'from pkg import answer\ndef run() -> int:\n    return answer()\n',
 'pkg':'from .core import answer\n__all__=["answer"]\n',
 'pkg.core':'def answer() -> int:\n    return 42\n'}),
('module relative import starts at its parent',{
 'main':'from pkg.consumer import result\ndef run() -> int:\n    return result()\n',
 'pkg':'',
 'pkg.core':'def answer() -> int:\n    return 40\n',
 'pkg.consumer':'from .core import answer\ndef result() -> int:\n    return answer()+2\n'}),
('transitive re-export and namespace access',{
 'main':'import pkg as api\ndef run() -> int:\n    return api.answer()\n',
 'pkg':'from .middle import answer\n',
 'pkg.middle':'from .core import answer\n',
 'pkg.core':'def answer() -> int:\n    return 42\n'}),
('from package imports supplied child module',{
 'main':'from pkg import core as impl\ndef run() -> int:\n    return impl.answer()\n',
 'pkg':'',
 'pkg.core':'def answer() -> int:\n    return 42\n'}),
('package can explicitly re-export its own child module',{
 'main':'from pkg import core\ndef run() -> int:\n    return core.answer()\n',
 'pkg':'from . import core\n',
 'pkg.core':'def answer() -> int:\n    return 42\n'}),
('nested package level two starts at root package',{
 'main':'from pkg.nested import result\ndef run() -> int:\n    return result()\n',
 'pkg':'',
 'pkg.core':'def answer() -> int:\n    return 42\n',
 'pkg.nested':'from ..core import answer\ndef result() -> int:\n    return answer()\n',
 'pkg.nested.marker':'MARKER=1\n'}),
]
for name,sources in CASES:
    u,manifest=link(sources,'main')
    assert not manifest['unresolved_imports']
    run_native(name,u,42)
sources={'main':'from pkg import public\ndef run() -> int:\n    return public()\n',
         'pkg':'from .core import answer\nfrom . import answer as public\n',
         'pkg.core':'def answer() -> int:\n    return 42\n'}
u,manifest=link(sources,'main');run_native('package may re-export an earlier imported binding',u,42)
for name,sources in [
 ('missing transitive symbol',{'main':'from pkg import answer\n','pkg':'from .core import answer\n','pkg.core':'def other() -> int:\n    return 42\n'}),
 ('cyclic re-export',{'main':'from aa import answer\n','aa':'from bb import answer\n','bb':'from aa import answer\n'}),
 ('missing child module',{'main':'from pkg import core\n','pkg':''}),
 ('self-import cannot read a later declaration',{'main':'from pkg import chosen\n','pkg':'from . import answer as chosen\ndef answer() -> int:\n    return 42\n','pkg.marker':''}),
 ('self-import cannot read a later imported binding',{'main':'from pkg import chosen\n','pkg':'from . import answer as chosen\nfrom .core import answer\n','pkg.core':'def answer() -> int:\n    return 42\n'}),
 ('package execution cannot be silently omitted',{'main':'from pkg.core import answer\n','pkg':'print("side effect")\n','pkg.core':'def answer() -> int:\n    return 42\n'}),
]:
    try:link(sources,'main')
    except ValueError:print('PASS rejects',name)
    else:raise AssertionError('unexpected acceptance: '+name)
print('PASS 7 package programs in both native modes and 6 explicit rejections')

