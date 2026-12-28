"""Run the existing standalone codegen cases in parallel; print JSONL outcomes."""
import os
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import test_codegen as suite

def run(i):
    name, test = suite.CASES[i]
    try:
        test()
        return i, name, 'PASS', ''
    except BaseException as error:
        return i, name, 'FAIL', str(error)

if __name__ == '__main__':
    os.chdir(Path(__file__).resolve().parents[1])
    failed = 0
    with ProcessPoolExecutor(max_workers=6) as pool:
        for row in pool.map(run, range(len(suite.CASES))):
            print(json.dumps(row), flush=True)
            failed += row[2] != 'PASS'
    raise SystemExit(bool(failed))
