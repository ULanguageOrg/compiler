"""Golden reference tokens from Repair 04, including deterministic generated cases."""
import pathlib,sys,json
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from u2c.tokenizer import tokenize
rows=json.loads((ROOT/'tests/fixtures/repair05-tokenizer.json').read_text())
for row in rows:
    try:actual={'tokens':[[x.kind,x.value,x.line,x.col] for x in tokenize(row['source'])]}
    except Exception as e:actual={'error':[type(e).__name__,str(e)]}
    expected={k:v for k,v in row.items() if k!='source'}
    assert actual==expected,(row['source'],actual,expected)
print(f'PASS {len(rows)}/{len(rows)} reference tokenization inputs')
