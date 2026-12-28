"""Regression: parser must make progress across layout and error recovery."""
import pathlib,runpy,signal,sys,collections
ROOT=pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'compiler'))
from u2c.parser import Parser
from u2c.tokenizer import tokenize
from u2c.ast_nodes import ErrorDispatch
class Timeout(Exception):pass
def alarm(*args):raise Timeout('parser timed out')
signal.signal(signal.SIGALRM,alarm)
rows=[r for r in runpy.run_path(str(ROOT/'tools/audit_reference_parser.py'))['corpus']() if r['kind']!='interp']
# Exercise the problematic layout directly, including the following statement.
rows.append(dict(name='multiline handler regression',source='f run() -> I\n\tfoo() x.on(\n\t\t(err: Error) => (\n\t\t\tlog(err.msg)\n\t\t\tnone\n\t\t)\n\t)\n\tr => 42\n'))
counts=collections.Counter(); failures=[]
for row in rows:
    signal.setitimer(signal.ITIMER_REAL,1.0)
    try:
        p=Parser(tokenize(row['source']));tree=p.parse_program()
        assert p.peek(0).kind=='EOF', repr(p.peek(0))
        if row['name']=='multiline handler regression':
            assert not p.errors,p.errors
            assert isinstance(tree.body[0].body[0].expr,ErrorDispatch),repr(tree)
            assert len(tree.body[0].body[0].expr.handlers)==1
            assert tree.body[0].body[-1].expr.value==42
        counts['terminated_with_diagnostics' if p.errors else 'terminated_without_diagnostics']+=1
    except Exception as exc:
        failures.append((row['name'],repr(exc)))
    finally:signal.setitimer(signal.ITIMER_REAL,0)
print(dict(counts));print('failures:',failures);print('cases:',len(rows));sys.exit(bool(failures))
