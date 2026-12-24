"""Checked related-class projection: normal U lint, native ABI and sanitizers."""
import argparse,json,os,pathlib,subprocess,sys,tempfile
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT,run_native,transpile
from u2c.linter import lint
BASE='''d Base
    value: I+M = 40
d Child : Base
    extra: I = 2
d Sibling : Base
    extra: I = 9
d Counter
    calls: I+M = 0
'''
CASES={
'null and mismatched subtype produce no reference':BASE+'''f amount(source: Base+N) -> I
    child = source.py_checked_as(Child)
    child != none & r => child.value+child.extra
    r => 0
f run() -> I
    r => 42+amount(Base())+amount(none)
''',
'checked downcast preserves the original object':BASE+'''f run() -> I
    source: Child+N+M = Child()
    child: Child+N+M = source.py_checked_as(Child)
    child == none & r => 0
    child.value = child.value+1
    source == none & r => 0
    r => child.value+source.value-40
''',
'projection evaluates receiver once without shadowing':BASE+'''f take(state: Counter+R+M) -> Child+N
    state << {calls: state.calls+1}
    r => Child()
f run() -> I
    _u_checked_as_1: Counter+R+M = Counter()
    child = take(_u_checked_as_1).py_checked_as(Child)
    child == none & r => 0
    r => child.value+_u_checked_as_1.calls+1
''',
'nonnullable reference can project to its own type':BASE+'''f run() -> I
    child = Child().py_checked_as(Child)
    child != none & r => child.value+child.extra
    r => 0
''',
'deep primary inheritance projection':BASE+'''d Leaf : Child
    bonus: I = 0
f read_leaf(source: Base+N) -> I
    leaf = source.py_checked_as(Leaf)
    leaf != none & r => leaf.value+leaf.extra+leaf.bonus
    r => 0
f run() -> I
    source: Leaf+N = Leaf()
    leaf = source.py_checked_as(Leaf)
    leaf != none & r => leaf.value+leaf.extra+leaf.bonus
    r => 0
''',
'canonical object ABI checks the runtime subtype':BASE+'''f read_child(source: Base+N) -> I
    child = source.py_checked_as(Child)
    child != none & r => child.value+child.extra
    r => 0
f run() -> I
    r => 42+read_child(Base())+read_child(none)
''',
}
ABI_MAIN='''int main(void){
    Child* child=Child__new(40,2);
    Sibling* sibling=Sibling__new(40,9);
    printf("%d\\n",u_read_child__Base((Base*)child)+u_read_child__Base((Base*)sibling)+u_read_child__Base(NULL));
    return 0;
}
'''
DEEP_ABI_MAIN='''int main(void){
    Leaf* leaf=Leaf__new(40,2,0);
    printf("%d\\n",u_read_leaf__Base((Base*)leaf)+u_read_leaf__Base(NULL));
    return 0;
}
'''
REJECT={
'nonleaf view is not an exact physical layout':BASE+'f run(value: Base) -> I\n    result=value.py_checked_as(Base)\n    r => 0\n',
'parent projection is not a canonical downcast':BASE+'f run(value: Child) -> I\n    result=value.py_checked_as(Base)\n    r => 0\n',
'scalar receiver':BASE+'f run(value: I) -> I\n    result=value.py_checked_as(Child)\n    r => 0\n',
'missing target':BASE+'f run(value: Base) -> I\n    result=value.py_checked_as()\n    r => 0\n',
'extra argument':BASE+'f run(value: Base) -> I\n    result=value.py_checked_as(Child,Child)\n    r => 0\n',
'unrelated classes':BASE+'f run(value: Counter) -> I\n    result=value.py_checked_as(Child)\n    r => 0\n',
'shadowed class name':BASE+'f run(value: Base, Child: I) -> I\n    result=value.py_checked_as(Child)\n    r => 0\n',
'reserved method declaration':'d Item\n    f py_checked_as() -> I\n        r => 42\n',
}
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sanitize',action='store_true');parser.add_argument('--output',type=pathlib.Path)
    args=parser.parse_args();results=[]
    if args.output:args.output.mkdir(parents=True,exist_ok=True)
    def tabs(source):
        return '\n'.join('\t'*((len(line)-len(line.lstrip(' ')))//4)+line.lstrip(' ') for line in source.splitlines())+'\n'
    for index,(label,source) in enumerate(CASES.items()):
        source=tabs(source)
        try:
            if args.output:(args.output/f'case-{index}.u').write_text(source)
            for optimized in ((False,) if args.sanitize else (False,True)):
                c,errors,_=transpile(source,run_optimizations=optimized);assert not errors,errors
                with tempfile.TemporaryDirectory() as directory:
                    directory=pathlib.Path(directory);(directory/'generated.c').write_text(c)
                    main=ABI_MAIN if label=='canonical object ABI checks the runtime subtype' else 'int main(void){printf("%d\\n",u_run());return 0;}\n'
                    if label=='deep primary inheritance projection':main=DEEP_ABI_MAIN
                    (directory/'harness.c').write_text('#include "generated.c"\n'+main)
                    flags=['-fsanitize=address,undefined','-fno-sanitize-recover=all','-fno-omit-frame-pointer','-no-pie'] if args.sanitize else []
                    subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if optimized else '-O0',*flags,'-I',str(ROOT/'u2c/runtime'),str(directory/'harness.c'),'-lm','-o',str(directory/'native')],capture_output=True,check=True,timeout=60)
                    result=subprocess.run([str(directory/'native')],capture_output=True,text=True,check=True,timeout=10,env={**os.environ,'ASAN_OPTIONS':'detect_leaks=0','UBSAN_OPTIONS':'halt_on_error=1'})
                    assert int(result.stdout)==42,result.stdout
                    if args.output:
                        suffix='sanitized' if args.sanitize else 'optimized' if optimized else 'unoptimized'
                        (args.output/f'case-{index}-{suffix}.c').write_text(c)
                        (args.output/f'case-{index}.harness.c').write_text(main)
                print('PASS',label,'ASan/UBSan' if args.sanitize else 'optimized' if optimized else 'unoptimized',flush=True)
            results.append({'case':label,'status':'PASS','sanitized':args.sanitize})
        except Exception as error:
            results.append({'case':label,'status':'FAIL','detail':repr(error),'stderr':str(getattr(error,'stderr',''))[-2500:]});print('FAIL',results[-1],flush=True)
    for label,source in REJECT.items():
        source=tabs(source)
        errors,*_=lint(source);ok=any('py_checked_as' in error for error in errors)
        results.append({'case':label,'status':'EXPECTED_REJECTION' if ok else 'FAIL','errors':errors})
        print('PASS rejects' if ok else 'FAIL accepts',label,flush=True)
    if args.output:(args.output/'summary.json').write_text(json.dumps(results,indent=2)+'\n')
    return int(any(r['status']=='FAIL' for r in results))
if __name__=='__main__':sys.exit(main())
