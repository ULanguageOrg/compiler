#!/usr/bin/env python3
"""Experimental tokenizer bootstrap, with complete differential outcomes.

No lint bypass. A non-strict *translation* is intentional for this audit only;
its review diagnostics and all semantic mismatches are reported. The exit
status is nonzero unless every reference case matches and no reviews remain.
"""
import argparse, collections, concurrent.futures, json, pathlib, resource, runpy, subprocess, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from u2c.codegen.generator import transpile

HARNESS = r'''
int main(void) {
    char* input = malloc(1048577); if (!input) return 2;
    size_t n=fread(input,1,1048576,stdin); if (!feof(stdin) || memchr(input,0,n)) return 2; input[n]=0;
    UList_Token_* tokens=u_tokenize__S(input);
    UTree* rows=u_tree_arr();
    for(int i=0;i<tokens->_slab.count;i++) {
        Token* tok=u_list_getraw_Token_(tokens,i); UTree* row=u_tree_arr();
        u_tree_push(row,u_tree_str(tok->kind)); u_tree_push(row,tok->value?tok->value:u_tree_null());
        u_tree_push(row,u_tree_int(tok->line)); u_tree_push(row,u_tree_int(tok->col));u_tree_push(rows,row);
    }
    puts(u_json_encode(rows));return 0;
}
'''

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=pathlib.Path,required=True)
    p.add_argument('--optimize',action='store_true')
    args=p.parse_args(); args.output.mkdir(parents=True,exist_ok=True)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    convert=runpy.run_path(str(ROOT.parent/'tools/py2u.py'))['convert_file']
    u=convert((ROOT/'u2c/tokenizer.py').read_text(),'tokenizer.py')
    (args.output/'tokenizer.u').write_text(u)
    review=[line for line in u.splitlines() if line.startswith('// PY2U REVIEW:')]
    c,errors,warnings=transpile(u,run_optimizations=args.optimize)
    meta={'translation_review':review,'lint_errors':[str(x) for x in errors],'lint_warnings':[str(x) for x in warnings],'optimization':args.optimize}
    def save(): (args.output/'summary.json').write_text(json.dumps(meta,indent=2))
    save()
    if errors or not c: return 1
    (args.output/'tokenizer.c').write_text(c)
    rows=json.loads((ROOT/'tests/fixtures/repair05-tokenizer.json').read_text())
    with tempfile.TemporaryDirectory() as tmp:
        tmp=pathlib.Path(tmp); source=tmp/'harness.c'; exe=tmp/'tokenizer'; source.write_text(c+HARNESS)
        build=subprocess.run(['gcc','-std=gnu11','-O2' if args.optimize else '-O0','-Werror','-I',str(ROOT/'u2c/runtime'),str(source),'-lm','-o',str(exe)],capture_output=True,timeout=90)
        meta['gcc_exit']=build.returncode; (args.output/'gcc.log').write_bytes(build.stdout+build.stderr); save()
        if build.returncode:return 1
        def run(row):
            try:
                proc=subprocess.run([str(exe)],input=row['source'].encode(),capture_output=True,timeout=2)
                if proc.returncode:return {**row,'status':'native-exit','exit':proc.returncode,'stderr':proc.stderr.decode(errors='replace')[:300]}
                actual=json.loads(proc.stdout)
                if actual==row.get('tokens'):return {'status':'match','source':row['source']}
                return {**row,'status':'mismatch','actual':actual}
            except subprocess.TimeoutExpired:return {**row,'status':'timeout'}
            except Exception as exc:return {**row,'status':'harness-error','harness_error':str(exc)}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:results=list(pool.map(run,rows))
    meta['outcomes']=dict(collections.Counter(r['status'] for r in results));meta['expected_python_exceptions']=sum('error' in row for row in rows)
    (args.output/'results.json').write_text(json.dumps(results,ensure_ascii=True,indent=2));save();print(json.dumps(meta,indent=2))
    return int(bool(review) or meta['outcomes'].get('match',0)!=len(rows))

if __name__=='__main__':sys.exit(main())
