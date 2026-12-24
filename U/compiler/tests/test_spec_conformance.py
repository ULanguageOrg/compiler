"""Executable spec probes for the Python reference compiler (not bootstrap).

Each positive case independently compiles and executes at O0 and O2, with
optimizations off/on in U. Negative cases demand a compiler diagnostic, not a
C compiler crash. Traps demand a nonzero exit AND the intended diagnostic.
JSONL is an explicit inventory, not a claim of full language coverage.
"""
import argparse, concurrent.futures, json, os, pathlib, subprocess, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from u2c.codegen.generator import transpile

CASES = []
def add(name, section, source, expected, kind='run'):
    CASES.append(dict(name=name, section=section, source=source, expected=expected, kind=kind))
def expr(name, section, expression, expected, setup=''):
    add(name,section,'f run() -> I\n'+(''.join('\t'+s+'\n' for s in setup.splitlines()) if setup else '')+'\tr => '+expression,expected)
def reject(name,section,source,expected): add(name,section,source,expected,'reject')
def trap(name,section,source,expected): add(name,section,source,expected,'trap')
# Operators: force dynamic operands so constant folding cannot hide C behavior.
for op in ['+','-','*','%','^','~&','~|','~^','~<','~>']:
    for a,b in [(7,3),(2,1),(11,2)]:
        result={'+':lambda:a+b,'-':lambda:a-b,'*':lambda:a*b,'%':lambda:a%b,'^':lambda:a**b,'~&':lambda:a&b,'~|':lambda:a|b,'~^':lambda:a^b,'~<':lambda:a<<b,'~>':lambda:a>>b}[op]()
        # no process exit-code truncation; native stdout is compared
        add(f'operator {op} ({a},{b})','operators',f'f calc(aa: I, bb: I) -> I\n\tr => {"I(aa ^ bb)" if op=="^" else f"aa {op} bb"}\nf run() -> I\n\tr => calc({a}, {b})',result)
for aa,bb in [(7,3),(-7,3),(7,-3),(-7,-3)]:
    add(f'explicit integer quotient {aa},{bb}', 'numeric', f'f calc(aa: I, bb: I) -> I\n\tr => I(aa / bb)\nf run() -> I\n\tr => calc({aa}, {bb})', int(aa/bb))
expr('double slash is a line comment','layout','7 // comment',7)
expr('precedence','operators','2 + 3 * 4',14)
expr('explicit grouping','operators','(2 + 3) * 4',20)
expr('comparison chain','operators','2 < 3 < 4 ? 1 ! 0',1)
expr('comparison chain false','operators','2 < 3 < 3 ? 1 ! 0',0)
expr('boolean ternary','flow','false ? 1 ! 2',2)
expr('truthy fallback zero','flow','0 | 8',8)
expr('truthy fallback nonzero','flow','3 | 8',3)
expr('null coalesce zero is present','null safety','vv ?? 8',0,'vv: I+N = 0')
expr('null coalesce absent','null safety','vv ?? 8',8,'vv: I+N = none')
expr('nullable parse success','null safety','I+N("0") ?? 9',0)
expr('nullable parse invalid','null safety','I+N("no") ?? 9',9)
expr('mutability compound','modifiers','vv',12,'vv: I+M = 4\nvv *= 3')
expr('increment','modifiers','vv',5,'vv: I+M = 4\nvv++')
expr('list first','lists','aa[1] | 0',10,'aa = [10, 20, 30]')
expr('list last via length','lists','aa[aa.len] | 0',30,'aa = [10, 20, 30]')
expr('list negative last (primer)','lists','aa[-1] | 0',30,'aa = [10, 20, 30]')
expr('list negative penultimate (primer)','lists','aa[-2] | 0',20,'aa = [10, 20, 30]')
expr('list concat','lists','aa.concat(bb).sum()',15,'aa = [1, 2]\nbb = [3, 4, 5]')
expr('list elementwise add length','lists','(aa + bb).len',2,'aa = [1, 2]\nbb = [3, 4]')
expr('list elementwise add value','lists','(aa + bb)[2] | 0',6,'aa = [1, 2]\nbb = [3, 4]')
expr('list map filter reduce','lists','aa.map(vv => vv * 2).filter(vv => vv > 3).reduce((ac, vv) => ac + vv, 0)',18,'aa = [1, 2, 3, 4]')
expr('list spread','lists','[...aa, 7].sum()',10,'aa = [1, 2]')
expr('list destructure','lists','xx * 10 + yy',12,'[xx, yy] = [1, 2]')
expr('map value lookup','maps','mm["two"] | 0',2,'mm = {"one": 1, "two": 2}')
expr('map default missing','maps','mm.get("missing", 7)',7,'mm = {"one": 1, "two": 2}')
expr('map default existing','maps','mm.get("one", 7)',1,'mm = {"one": 1, "two": 2}')
expr('map key presence','maps','mm.has("two") ? 1 ! 0',1,'mm = {"one": 1, "two": 2}')
expr('set dedup','sets','Set(aa).len',2,'aa = [1, 2, 1]')
expr('range inclusive','ranges','[1..5].sum()',15)
expr('range exclusive','ranges','[1...5].sum()',10)
expr('range step star','ranges','([0..10]*2).sum()',30)
expr('range step semicolon (primer)','ranges','[1..7; 3].sum()',12)
expr('range descending','ranges','[5..1].sum()',15)
expr('string length','strings','"abc".len',3)
expr('string equality','strings','("ab" + "c") == "abc" ? 1 ! 0',1)
expr('string conversion','strings','I(S(42))',42)
expr('rational exact comparison','numeric','(1 / 3) * 3 == Q(1, 1) ? 1 ! 0',1)
expr('rational to integer','numeric','I(7 / 2)',3)
expr('mixed numeric promotion','numeric','I(2 * 1.5)',3)
expr('dot product','numeric','I([1, 2] @ [3, 4])',11)
add('named args','functions','f pick(aa: I, bb: I = 2, cc: I = 3) -> I\n\tr => aa * 100 + bb * 10 + cc\nf run() -> I\n\tr => pick(1, cc: 4, bb: 5)',154)
add('recursive function','functions','f fib(nn: I) -> I\n\tnn < 2 ? r => nn\n\tr => fib(nn - 1) + fib(nn - 2)\nf run() -> I\n\tr => fib(8)',21)
add('generic class construction','classes','d Box[T]\n\tvalue: T\nf run() -> I\n\tobj = Box[I]({value: 42})\n\tr => obj.value',42)
add('class fields default and named','classes','d Point\n\txx: I = 3\n\tyy: I = 4\nf run() -> I\n\tobj = Point(yy: 8)\n\tr => obj.xx * 10 + obj.yy',38)
add('infinite loop stops','iteration','f run() -> I\n\ttot: I+M = 0\n\t[1..w].on(vv => (\n\t\ttot = tot + vv\n\t\tvv == 4 ? true ! none\n\t))\n\tr => tot',10)
add('bounded handler final true stops','iteration','f run() -> I\n\ttot: I+M = 0\n\t[1..10].on(vv => (\n\t\ttot = tot + vv\n\t\tvv == 3 ? (tot = tot + 10; true) ! none\n\t))\n\tr => tot',16)
add('explicit z call (primer)','compile time','z f twice(nn: I) -> I\n\tr => nn * 2\nf run() -> I\n\tr => z twice(21)',42)
add('compile time function ordinary call','compile time','z f twice(nn: I) -> I\n\tr => nn * 2\nf run() -> I\n\tr => twice(21)',42)
# Width checks at declaration boundaries; all must be compiler diagnostics.
for typ,lo,hi in [('I8',-128,127),('I16',-32768,32767),('I32',-2147483648,2147483647),('I64',-9223372036854775808,9223372036854775807),('U8',0,255),('U16',0,65535),('U32',0,4294967295),('U64',0,18446744073709551615)]:
    for val in [lo-1,hi+1]:
        reject(f'{typ} out of range literal {val}','arithmetic safety',f'f run() -> I\n\tvv: {typ} = {val}\n\tr => 1','fit|range')
# Dynamic boundary and return-path probes (do not assume the implementation passes).
for typ in ['I8','I16','U8','U16','U32','U64']:
    add(f'{typ} rational division','numeric',f'f calc(aa: {typ}, bb: {typ}) -> I\n\tr => (aa / bb) * bb == aa ? 1 ! 0\nf run() -> I\n\tr => calc(7, 3)',1)
add('nullable scalar return zero','null safety','f give() -> I+N\n\tr => 0\nf run() -> I\n\tr => give() ?? 9',0)
add('nullable scalar argument zero','null safety','f pick(vv: I+N) -> I\n\tr => vv ?? 9\nf run() -> I\n\tr => pick(0)',0)
# Rejections: match the diagnostic category rather than accepting any failure.
reject('immutable local mutation','modifiers','f run() -> I\n\tvv = 1\n\tvv = 2\n\tr => vv','immut|mutable|const')
reject('nonboolean condition','flow','f run() -> I\n\tr => 5 ? 1 ! 2','condition|type L|boolean')
reject('nonboolean guard','flow','f run() -> I\n\t5 & log("x")\n\tr => 1','guard|condition|type L|boolean')
reject('return nullable to nonnull','null safety','f run(vv: I+N) -> I\n\tr => vv','nullable|\\+N')
reject('assign wrong type','types','f run() -> I\n\tvv: I = "x"\n\tr => vv','type|assign|expect')
reject('return wrong type','types','f run() -> I\n\tr => "x"','type|return|expected')
reject('unknown identifier','names','f run() -> I\n\tr => missing','defined|unknown|undeclared')
reject('one letter variable','names','f run() -> I\n\tx = 4\n\tr => x','identifier|single|reserved|keyword|expected')
reject('space indentation','layout','f run() -> I\n    r => 1','indent|tab|space')
reject('duplicate named arg','functions','f pick(aa: I = 1) -> I\n\tr => aa\nf run() -> I\n\tr => pick(aa: 2, aa: 3)','duplicate|twice')
reject('infinite range value','iteration','f run() -> I\n\taa = [1..w]\n\tr => 1','infinite|range')
reject('infinite range no exit','iteration','f run() -> I\n\t[1..w].on(vv => none)\n\tr => 1','infinite|signal|true|exit')
# Safety probes: the spec promises signed overflow traps; sanitizer checks also
# distinguish raw C undefined behavior from a controlled U error.
for typ, maxval in [('I8',127),('I16',32767),('I32',2147483647),('I64',9223372036854775807)]:
    trap('signed overflow '+typ,'arithmetic safety',f'f calc(aa: {typ}, bb: {typ}) -> {typ}\n\tr => aa + bb\nf run() -> I\n\tr => I(calc({maxval}, 1))','overflow')
trap('remainder by zero','arithmetic safety','f calc(aa: I, bb: I) -> I\n\tr => aa % bb\nf run() -> I\n\tr => calc(2, 0)','zero|division')

# Unsigned fixed-width arithmetic is specified to wrap; keep the arithmetic
# inside typed functions and check before a widening conversion can hide it.
for typ,bits in [('U8',8),('U16',16),('U32',32),('U64',64)]:
    maximum=2**bits-1
    for op,aa,bb,want in [('+',maximum,1,0),('-',0,1,maximum),('*',maximum,maximum,1),('%',7,3,1)]:
        add(f'{typ} modular {op}', 'unsigned arithmetic', f'f calc(aa: {typ}, bb: {typ}) -> {typ}\n\tr => aa {op} bb\nf run() -> I\n\tr => calc({aa}, {bb}) == {want} ? 1 ! 0',1)
    add(f'{typ} wrap before comparison', 'unsigned arithmetic', f'f calc(aa: {typ}, bb: {typ}) -> I\n\tr => (aa + bb) == 0 ? 1 ! 0\nf run() -> I\n\tr => calc({maximum}, 1)',1)
    trap(f'{typ} remainder by zero','unsigned arithmetic',f'f calc(aa: {typ}, bb: {typ}) -> {typ}\n\tr => aa % bb\nf run() -> I\n\tr => I(calc(2, 0))','zero|division')
expr('unsigned literal decimal','unsigned arithmetic','255u == 255 ? 1 ! 0',1)
expr('unsigned literal hex','unsigned arithmetic','0xffu == 255 ? 1 ! 0',1)
expr('unsigned literal binary','unsigned arithmetic','0b1010u == 10 ? 1 ! 0',1)
expr('bare unsigned type','unsigned arithmetic','vv == 5 ? 1 ! 0',1,'vv: U = 5')


def run_case(job):
    case,opt=job
    import re
    row={**case,'optimize':opt}
    try:
        c,errors,warnings=transpile(case['source'],run_optimizations=opt)
        row['warnings']=warnings
        if case['kind']=='reject':
            row.update(status='PASS' if errors and re.search(case['expected'],'\n'.join(errors),re.I) else 'FAIL',stage='lint',detail=errors)
            return row
        if errors:
            row.update(status='FAIL',stage='lint',detail=errors);return row
        with tempfile.TemporaryDirectory() as tmp:
            tmp=pathlib.Path(tmp)
            (tmp/'test.c').write_text(c+'\n#include <stdio.h>\nint main(void){printf("%d\\n", u_run());return 0;}\n')
            args=['gcc','-std=gnu11','-O2' if opt else '-O0','-Werror=int-conversion','-Werror=incompatible-pointer-types','-I',str(ROOT/'u2c/runtime'),str(tmp/'test.c'),'-o',str(tmp/'test'),'-lm']
            cr=subprocess.run(args,capture_output=True,text=True,timeout=40)
            if cr.returncode:
                row.update(status='FAIL',stage='C build',detail=cr.stderr[-4000:]);return row
            rr=subprocess.run([str(tmp/'test')],capture_output=True,text=True,timeout=5,cwd=tmp)
            if case['kind']=='trap':
                ok=rr.returncode!=0 and bool(re.search(case['expected'],rr.stderr,re.I))
            else: ok=rr.returncode==0 and rr.stdout.strip()==str(case['expected'])
            row.update(status='PASS' if ok else 'FAIL',stage='native',detail={'exit':rr.returncode,'stdout':rr.stdout,'stderr':rr.stderr[-2000:]})
    except Exception as ex: row.update(status='FAIL',stage='exception',detail=repr(ex))
    return row

if __name__=='__main__':
    assert os.getenv('U_FORCE_CODEGEN')!='1' and os.getenv('U_TRANSPILED')!='1'
    ap=argparse.ArgumentParser();ap.add_argument('--jobs',type=int,default=4);ap.add_argument('--match',default='');args=ap.parse_args()
    jobs=[(case,opt) for case in CASES if args.match.lower() in case['name'].lower() for opt in ([False] if case['kind']=='reject' else [False,True])]
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.jobs) as ex:
        rows=list(ex.map(run_case,jobs))
    for row in rows: print(json.dumps(row,default=str),flush=True)
    sys.exit(any(row['status']!='PASS' for row in rows))
