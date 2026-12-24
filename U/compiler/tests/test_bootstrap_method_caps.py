"""Pure source methods are not DB operations; effects still propagate."""
import pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from u2c.linter import lint
for method,caller,expected in [('', '',False),('+C(NetFetch)','',True),('+C(NetFetch)','+C(NetFetch)',False)]:
    src=f'd Thing\n\tf{method} count() -> I\n\t\tr => 42\nf{caller} run() -> I\n\tobj = Thing()\n\tr => obj.count()\n'
    errors,_,_,_=lint(src)
    assert bool(errors)==expected,(src,errors)
    if expected:assert any('requires +C(NetFetch)' in e for e in errors),errors
    print('PASS method capability',method or 'pure',caller or 'pure',flush=True)
