"""Type gates for codepoint transport and opaque immutable text indexing."""
import pathlib,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from u2c.linter import lint

VALID=[
 'f run() -> S\n\titems: [I] = [65,0,66]\n\tr => items.py_codepoint_wire()\n',
 'f run() -> S\n\tview = "é😀x".py_indexed_text()\n\tr => view.py_index_at(-1)\n',
 'f run() -> S\n\tview = "é😀x".py_indexed_text()\n\tr => view.py_index_slice(-3,-1,false)\n',
 'f run() -> I\n\tview = "é😀x".py_indexed_text()\n\tr => view.py_index_length()\n',
]
INVALID=[
 'f run(value: I+N+M) -> L\n\tr => value == none || ((value = none) == none && value > 0)\n',
 'f run(value: [S]+N, flag: L) -> L\n\tr => flag || value.len > 0\n',
 'f run() -> I\n\tvalues: [I] = [1,2,3]\n\tsnapshot = values.c(2)\n\tr => 42\n',
 'f run() -> S\n\titems: [I]+N = none\n\tr => items.py_codepoint_wire()\n',
 'f run() -> S\n\titems: [S] = ["65"]\n\tr => items.py_codepoint_wire()\n',
 'f run() -> S\n\titems: [I+N] = [none]\n\tr => items.py_codepoint_wire()\n',
 'f run() -> S\n\titems: [I] = [65]\n\tr => items.py_codepoint_wire(1)\n',
 'f run(text: S+N) -> I\n\tview = text.py_indexed_text()\n\tr => 42\n',
 'f run() -> I\n\tview = "text".py_indexed_text(1)\n\tr => 42\n',
 'f run() -> I\n\tr => "text".py_index_length()\n',
 'f run() -> S\n\tview = "text".py_indexed_text()\n\tr => view.py_index_at()\n',
 'f run() -> S\n\tview = "text".py_indexed_text()\n\tr => view.py_index_at("1")\n',
 'f run(index: I+N) -> S\n\tview = "text".py_indexed_text()\n\tr => view.py_index_at(index)\n',
 'f run() -> S\n\tview = "text".py_indexed_text()\n\tr => view.py_index_slice(0,1,0)\n',
 'f run() -> I\n\tview = PyTextIndex()\n\tr => 42\n',
 'd PyTextIndex\n\tvalue: I\nf run() -> I\n\tr => 42\n',
]
def run():
    for source in VALID:
        errors,*_=lint(source);assert not errors,(source,errors)
    for source in INVALID:
        errors,*_=lint(source);assert errors,source
    print(str(len(VALID))+' valid intrinsic programs and '+str(len(INVALID))+' type rejections verified')
    return True
if __name__=='__main__':sys.exit(0 if run() else 1)
