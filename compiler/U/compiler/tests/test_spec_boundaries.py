"""Additional safety/semantic gap probes; failing assertions stay visible."""
import concurrent.futures, json, sys
from test_spec_conformance import run_case

CASES=[]
def probe(name, source, expected, kind='run', section='safety boundaries'):
    CASES.append(dict(name=name,source=source,expected=expected,kind=kind,section=section))
for index in (0,4):
    probe(f'dynamic list bounds {index}',f'f get_value(aa: [I] +R, ii: I) -> I\n\tr => aa[ii]\nf run() -> I\n\tr => get_value([1, 2, 3], {index})','bound|index','trap')
probe('literal zero list index','f run() -> I\n\taa = [1, 2, 3]\n\tr => aa[0]','index|1-based|zero','reject')
probe('overflow increment','f calc(aa: I) -> I\n\tvv: I+M = aa\n\tvv++\n\tr => vv\nf run() -> I\n\tr => calc(2147483647)','overflow','trap')
probe('overflow compound assignment','f calc(aa: I) -> I\n\tvv: I+M = aa\n\tvv += 1\n\tr => vv\nf run() -> I\n\tr => calc(2147483647)','overflow','trap')
probe('overflow negation','f calc(aa: I) -> I\n\tr => -aa\nf run() -> I\n\tr => calc(-2147483648)','overflow','trap')
probe('integer conversion of infinite rational','f calc(aa: I, bb: I) -> I\n\tr => I(aa / bb)\nf run() -> I\n\tr => calc(2, 0)','zero|infinite|range|conversion|overflow','trap')
probe('integer conversion above I32 maximum','f calc(aa: R) -> I\n\tr => I(aa)\nf run() -> I\n\tr => calc(2147483648.0)','range|conversion|overflow','trap')
probe('shift count out of range','f calc(aa: I, bb: I) -> I\n\tr => aa ~< bb\nf run() -> I\n\tr => calc(1, 32)','shift|range|bound','trap')
probe('dynamic narrow integer parameter','f calc(aa: I8) -> I\n\tr => aa\nf call(aa: I) -> I\n\tr => calc(aa)\nf run() -> I\n\tr => call(128)','range|overflow|fit','trap')
probe('byte arithmetic rejected','f calc(aa: B, bb: B) -> B\n\tr => aa + bb\nf run() -> I\n\tr => 1','byte|arithmetic|operator|type','reject')
probe('null short-circuit preserves zero','f run() -> I\n\tvv: I+N = 0\n\tr => vv ?? (I("bad"))',0)
if __name__=='__main__':
    jobs=[(c,opt) for c in CASES for opt in ([False] if c['kind']=='reject' else [False,True])]
    bad=0
    with concurrent.futures.ProcessPoolExecutor(max_workers=3) as ex:
        for row in ex.map(run_case,jobs):
            print(json.dumps(row,default=str),flush=True);bad+=row['status']!='PASS'
    sys.exit(bool(bad))
