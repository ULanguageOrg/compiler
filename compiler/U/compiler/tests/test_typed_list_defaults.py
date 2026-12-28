"""Empty explicit/default list arguments use the resolved parameter's native ABI."""
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import run_native
CASES = {
'fresh string list defaults': '''f count(values: [S] +M = []) -> I
	values.push("item")
	r => values.length
f run() -> I
	r => count() * 20 + count() * 20 + count([]) * 2
''',
'wide integer list defaults': '''f amount(values: [I64] +M = []) -> I
	values.push(42)
	r => I(values[1])
f run() -> I
	r => amount()
''',
'nullable class list method defaults': '''d Item
	value: I = 42
	dummy: I = 0
	f amount(values: [Item+N] +M = []) -> I
		values.push(none)
		values.push(t)
		r => values.length
f run() -> I
	item = Item()
	r => item.amount() * 20 + item.amount([])
''',
'float list defaults': '''f amount(values: [N] +M = []) -> I
	values.push(42.0)
	r => I(values[1])
f run() -> I
	r => amount()
''',
}
if __name__ == '__main__':
    failures=0
    for label,source in CASES.items():
        try:run_native(label,source,42)
        except Exception as exc:
            print('FAIL',label,repr(exc),str(getattr(exc,'stderr',''))[-2500:],flush=True)
            failures+=1
    sys.exit(bool(failures))
