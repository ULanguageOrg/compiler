"""Typed Python text, slice, and truth-context differential tests."""
import pathlib,runpy,subprocess,sys,tempfile,os
ROOT=pathlib.Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT))
from u2c.codegen.generator import transpile
convert=runpy.run_path(str(ROOT.parent/'tools/py2u.py'))['convert_file']
CASES={
'literal ASCII braces and quotes': 'aa = "{name} {{value}} \\\' \\\""\nreturn len(aa)',
'literal Unicode braces and quotes': 'aa = "é{na😀me}漢 \\\' \\\""\nreturn len(aa)',
'UTF8 length': 'aa = "é😀xyz"\nreturn len(aa)',
'UTF8 index': 'aa = "é😀xyz"\nreturn 42 if aa[1] == "😀" and aa[-1] == "z" else 0',
'UTF8 slice': 'aa = "é😀xyz"\nreturn 42 if aa[1:3] == "😀x" and aa[-2:] == "yz" else 0',
'clip slice': 'aa = "é😀xyz"\nreturn 42 if aa[-100:100] == aa and aa[4:1] == "" and aa[:0] == "" else 0',
'list slice': 'aa = [10, 20, 30, 40]\nbb = aa[-3:99]\nreturn len(bb) * 100 + bb[0] + bb[-1]',
'list empty slice': 'aa = [10, 20, 30, 40]\nreturn len(aa[:0]) + len(aa[3:1]) + len(aa[100:])',
'list clip': 'aa = [10, 20, 30, 40]\nreturn len(aa[-100:]) + len(aa[:-1])',
'list strings slice': 'aa = ["a", "b", "c"]\nbb = aa[1:]\nreturn 42 if bb[0] == "b" and len(bb) == 2 else 0',
'condition integer': 'aa = 0\nif aa:\n    return 0\nreturn 42',
'condition text': 'aa = ""\nif aa:\n    return 0\nreturn 42',
'condition empty list': 'aa: list[int] = []\nif aa:\n    return 0\nreturn 42',
'while integer': 'aa = 5\nbb = 0\nwhile aa:\n    bb += aa\n    aa -= 1\nreturn bb',
'short circuit typed truth': 'aa = 0\nif aa and 5 // aa > 1:\n    return 0\nreturn 42',
'lazy ternary inside guard': 'aa = 0\nbb = 42\nif aa:\n    bb = 5 // aa if aa > 2 else 7\nreturn bb',
'call return type': 'aa = text()\nreturn len(aa[1:])',
'global type': 'return len(WORDS[1:])',
'field type': 'pp = Pair("abc")\nreturn len(pp.value[1:])',
'branch scalar join true': 'flag = True\nif flag:\n    val = 42\nelse:\n    val = 0\nreturn val',
'branch scalar join false': 'flag = False\nif flag:\n    val = 0\nelse:\n    val = 42\nreturn val',
'nested conditional tail': 'aa = 0\nif True:\n    if False:\n        aa = 1\n    else:\n        aa = 40\naa += 2\nreturn aa',
'integer min max': 'aa = max(-3, 42)\nbb = min(10, -2)\nreturn aa + bb',
'string membership': 'aa = "é😀xyz"\nreturn 42 if "😀x" in aa and "zq" not in aa else 0',
'list string membership': 'aa = ["a", "xy"]\nneedle = "zxy"[1:]\nreturn 42 if needle in aa and "x" not in aa else 0',
'list integer membership': 'aa = [3, 5, 7]\nreturn 42 if 5 in aa and 8 not in aa else 0',
'python replace all': 'aa = "1_000_000"\nreturn 42 if aa.replace("_", "") == "1000000" else 0',
 'Unicode digit predicate': 'aa = "²١"\nreturn 42 if aa.isdigit() and not "x".isdigit() else 0',
 'Unicode alnum predicate': 'aa = "é١"\nreturn 42 if aa.isalnum() and not "😀".isalnum() else 0',
 'Unicode upper predicate': 'aa = "É1"\nreturn 42 if aa.isupper() and not "é".isupper() and not "123".isupper() else 0',
 'Unicode ord': 'aa = "😀"\nreturn ord(aa)',
 'Unicode substring index': 'aa = "é😀a😀"\nreturn aa.index("😀", 2)',
 'integer base two': 'aa = "-0b101"\nreturn int(aa, 2)',
 'integer base sixteen': 'aa = "0xFF"\nreturn int(aa, 16)',
 'Python text join': 'aa = ["é", "😀", "x"]\nreturn 42 if "-".join(aa) == "é-😀-x" else 0',
'branch text join': 'flag = False\nif flag:\n    val = "bad"\nelse:\n    val = "abc"\nreturn len(val[1:])',
}
PREFIX={'call return type':'def text() -> str:\n    return "😀xyz"\n\n','global type':'WORDS: str = "abcd"\n\n','field type':'class Pair:\n    def __init__(self, value: str):\n        self.value = value\n\n'}
fail=0
for name,body in CASES.items():
    source=PREFIX.get(name,'')+'def run() -> int:\n'+''.join('    '+line+'\n' for line in body.splitlines())
    try:
        ns={}; exec(source,ns); expected=ns['run'](); u=convert(source,name,strict=True)
        for opt in (False,True):
            c,errors,warnings=transpile(u,run_optimizations=opt); assert not errors, (u,errors)
            with tempfile.TemporaryDirectory() as d:
                f=pathlib.Path(d)/'test.c'; f.write_text(c+'\nint main(void){printf("%d\\n",u_run());return 0;}\n')
                subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if opt else '-O0','-I',str(ROOT/'u2c/runtime'),str(f),'-lm','-o',d+'/test'],check=True,capture_output=True,timeout=30)
                actual=int(subprocess.check_output([d+'/test'],text=True,timeout=5)); assert expected==actual,(expected,actual,u)
            print('PASS',name,'optimized' if opt else 'unoptimized',flush=True)
    except Exception as e:
        fail+=1; print('FAIL',name,repr(e),getattr(e,'stderr',b'')[-1500:],flush=True)
for src in ['def run() -> str:\n    return "abc"[::2]\n','def run() -> str:\n    return "abc"[::-1]\n']:
    try: convert(src,strict=True)
    except ValueError: print('PASS strict unsupported slice rejection')
    else: fail+=1; print('FAIL strict unsupported slice rejection')
for src in ['f run(ss: S) -> S\n\tr => ss.py_text_at("bad")\n','f run(ss: S) -> S\n\tr => ss.py_text_slice(1, 2)\n']:
    _,err,_=transpile(src); assert err,src; print('PASS typed adapter rejection')
sys.exit(bool(fail))
