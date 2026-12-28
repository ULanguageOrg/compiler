"""Native semantic regressions for explicit production Block nodes."""
from test_release_regressions import run

CASES = {
    'both block arms retain return values': '''f choose(flag: L) -> I
	flag ?
		r => 20
	!
		r => 22
f run() -> I
	r => choose(true) + choose(false)
''',
    'lambda Block retains captured mutation and tail': '''f run() -> I
	total: I +M = 0
	[1..3].on(value => (
		total = total + value
		none
	))
	r => total * 7
''',
    'Block expression keeps statement order and value': '''f run() -> I
	value: I +M = 0
	answer = (value = 20; value = value + 1; value * 2)
	r => answer
''',
    'list literal stays a value inside a Block': '''f run() -> I
	vals = [20,22]
	answer = (first = vals[1]; second = vals[2]; first + second)
	r => answer
''',
}

if __name__ == '__main__':
    for name, source in CASES.items():
        run(name, source, 42)
