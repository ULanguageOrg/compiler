"""Native differential tests of the real linked compiler's type/signature modules.
The complete linked diagnostic translation still has review markers: this test
exercises only the named methods, not the unverified methods or tokenizer.
"""
import json, os, pathlib, random, re, runpy, subprocess, sys, tempfile
ROOT=pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'compiler'))
from u2c.ast_nodes import ModType
from u2c.sigs import FuncSig
from u2c.parser import _modifier_prefix
from u2c.linter import lint
from u2c.codegen.generator import transpile
api=runpy.run_path(str(ROOT/'tools/py2u.py'))
MODULES=['ast_nodes','tokenizer','sigs']
sources={f'u2c.{n}':(ROOT/'compiler/u2c'/f'{n}.py').read_text() for n in MODULES}
sources['audit.entry']='import u2c.ast_nodes as nodes\nimport u2c.tokenizer as tokens\nimport u2c.sigs as sigs\n'
PATTERN=r'[+-][RMNVCAFWG](?:\([^)]*\))?'
rng=random.Random(70)
CASES=['','U','I','I-M','Point+R+M',' Point+M(MVCC)+M ','+M(','S+M(foo+R) -N','[I-M]','É😀+R','\u2003I\u3000','A+G+G+M+M(x)']
CASES += [''.join(rng.choice(['I','U','+R','-M','+M(MVCC)','(',')',' ','+G','é','😀','X','+C(x)']) for _ in range(rng.randrange(1,12))) for _ in range(100)]
# Check all scanner and canonicalization changes against the previous algorithm.
for text in CASES:
    obj=ModType.parse(text)
    base=re.sub(PATTERN,'',text).strip();base='U32' if base=='U' else base
    assert (obj.base,obj.mods)==(base,re.findall(PATTERN,text)),text
    assert repr(obj)==base+''.join(sorted(set(obj.mods))),text
    duplicate=ModType(obj.base,list(reversed(obj.mods))+obj.mods)
    assert duplicate==obj and hash(duplicate)==hash(obj),text
print('PASS Python ModType old-algorithm equivalence',len(CASES),flush=True)
for _ in range(1000):
    text=''.join(rng.choice('+-RMNVCAFWGUDx?') for _ in range(rng.randrange(6)))
    for signs,letters in [('+','RMNVCAFWG'),('+-','RMNVCAFWG'),('-','MN')]:
        assert _modifier_prefix(text,signs,letters)==bool(re.match('['+re.escape(signs)+']['+letters+']',text))
print('PASS Python modifier prefix reference',3000,flush=True)
u,manifest=api['convert_modules'](sources,'audit.entry',strict=False)
errors,warnings,*_=lint(u,'linked-frontend.u');assert not errors,errors
print('PASS linked frontend lint',len(warnings),'warnings',sum(l.startswith('// PY2U REVIEW:') for l in u.splitlines()),'review markers',flush=True)
# Direct C harness calls the generated functions; there is no Python runtime,
# C output rewriting, or stub for any called function.
HARNESS=r'''
int main(int argc, char** argv) {
    if (argc < 2) return 2;
    if (strcmp(argv[1],"type")==0 && argc==3) {
        Py_u2c_ast_nodes_ModType* obj=u_Py_u2c_ast_nodes_ModType__parse__S(argv[2]);
        const char* policy=u_Py_u2c_ast_nodes_ModType__policy_of__S(obj,"+M");
        printf("%s\n%d\n%d\n%s\n",u_Py_u2c_ast_nodes_ModType____repr__(obj),u_Py_u2c_ast_nodes_ModType____hash__(obj),u_Py_u2c_ast_nodes_ModType__has__S(obj,"+M"),policy?policy:"<absent>");
        return 0;
    }
    if (strcmp(argv[1],"sig")==0 && argc==5) {
        UList_PyTupleRecord1_* ps=u_list_new_PyTupleRecord1_(0);
        u_list_push_PyTupleRecord1_(ps,PyTupleRecord1__new("a",u_Py_u2c_ast_nodes_ModType__parse__S(argv[4])));
        Py_u2c_sigs_FuncSig* sig=Py_u2c_sigs_FuncSig__new(NULL,"call",ps,u_list_new_PyTupleRecord2_(0),u_Py_u2c_ast_nodes_ModType__parse__S("I"),false,*argv[2]?argv[2]:NULL,u_list_new_char_ptr(0),*argv[3]?argv[3]:NULL);
        puts(u_Py_u2c_sigs_FuncSig__mangled_name(sig));return 0;
    }
    return 2;
}
'''
for optimize in (False,True):
    c,errors,_=transpile(u,run_optimizations=optimize);assert not errors,errors
    with tempfile.TemporaryDirectory() as d:
        p=pathlib.Path(d);(p/'frontend.c').write_text(c+'\n'+HARNESS)
        subprocess.run(['gcc','-std=gnu11','-Werror=int-conversion','-Werror=incompatible-pointer-types','-O2' if optimize else '-O0','-I',str(ROOT/'compiler/u2c/runtime'),str(p/'frontend.c'),'-lm','-o',str(p/'frontend')],check=True,capture_output=True,timeout=90)
        passed=0
        for text in CASES:
            obj=ModType.parse(text);expected=f'{obj!r}\n{hash(obj)}\n{int(obj.has("+M"))}\n{obj.policy_of("+M") if obj.policy_of("+M") is not None else "<absent>"}\n'
            actual=subprocess.check_output([str(p/'frontend'),'type',text],text=True,timeout=5)
            assert actual==expected,(text,expected,actual,optimize);passed+=1
        for owner,parent in [('', ''),('Class.Type',''),('Class.Type','outer__scope'),('','outer')]:
            for typ in ['I','U','[I]','É😀']:
                sig=FuncSig(None,'call',[('a',ModType.parse(typ))],[],ModType('I'),owner_class=owner or None,parent_func=parent or None)
                expected=sig.mangled_name()+'\n';actual=subprocess.check_output([str(p/'frontend'),'sig',owner,parent,typ],text=True,timeout=5)
                assert actual==expected,(owner,parent,typ,expected,actual,optimize);passed+=1
        print('PASS linked native type/signature cases',passed,'optimized' if optimize else 'unoptimized',flush=True)
