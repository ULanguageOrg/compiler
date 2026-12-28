"""Native constructor and Python text-adapter regression tests."""
import pathlib,sys,subprocess,tempfile
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from u2c.codegen.generator import transpile
SRC='''d Token
\tvalue: Tree +N
f integer() -> Token
\tr => Token(value: 42)
f boolean() -> Token
\tr => Token(value: true)
f text() -> Token
\tr => Token(value: "abc")
f absent() -> Token
\tr => Token(value: none)
f from_integer(vv: I) -> Token
\tr => Token(value: vv)
f from_boolean(vv: L) -> Token
\tr => Token(value: vv)
f from_text(vv: S) -> Token
\tr => Token(value: vv)
f numeric() -> Token
\tr => Token(value: 1.5)
'''
BODY=r'''
int main(void) {
    UTree *a=u_integer()->value, *b=u_boolean()->value, *c=u_text()->value;
    if(!a || a->kind != U_TREE_INT || a->as.i != 42) return 1;
    if(!b || b->kind != U_TREE_BOOL || !b->as.b) return 2;
    if(!c || c->kind != U_TREE_STR || strcmp(c->as.s,"abc")) return 3;
    if(u_absent()->value != NULL) return 4;
    a=u_from_integer__I(0)->value; b=u_from_boolean__L(false)->value; c=u_from_text__S("xyz")->value;
    if(!a || a->kind!=U_TREE_INT || a->as.i!=0) return 5;
    if(!b || b->kind!=U_TREE_BOOL || b->as.b) return 6;
    if(!c || c->kind!=U_TREE_STR || strcmp(c->as.s,"xyz")) return 7;
    a=u_numeric()->value; if(!a || a->kind!=U_TREE_NUM || a->as.n!=1.5) return 8;
    return 0;
}
'''
for opt in (False,True):
    code,errors,warnings=transpile(SRC,run_optimizations=opt);assert not errors,errors
    with tempfile.TemporaryDirectory() as d:
        p=pathlib.Path(d)/'test.c';p.write_text(code+BODY)
        subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if opt else '-O0','-I',str(ROOT/'u2c/runtime'),str(p),'-lm','-o',d+'/test'],check=True,capture_output=True,timeout=30)
        subprocess.run([d+'/test'],check=True,timeout=10)
    print('PASS eight tagged constructor fields', 'optimized' if opt else 'unoptimized',flush=True)
