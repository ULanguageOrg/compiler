"""WGSL / +R(GPU) emitter tests.

Two verification tiers, kept honest and distinct:
  (1) WGSL kernels: emitted from real U handler ASTs, then VALIDATED AND
      EXECUTED on a real WebGPU device (wgpu-native's llvmpipe software
      backend) — the same compile-AND-run bar the rest of the suite holds.
  (2) Host C over webgpu.h: emitted and COMPILED against the real standardized
      webgpu.h header. Not executed (no emcc/Dawn/GPU in CI), so this is a
      "compiles against the real header" bar, explicitly weaker than (1) and
      labelled as such.

If wgpu (tier 1) or a C compiler + webgpu.h (tier 2) is unavailable, the
affected tests skip cleanly rather than fail — the emitter is deterministic
Python and always importable.
"""
import os, sys, subprocess, shutil, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from u2c.codegen.wgsl import (
    emit_map_shader, emit_reduce_sum_shader, emit_map_shader_from_handler,
    emit_host_map_c, lower_handler_to_wgsl, WgslLowerError,
)
from u2c.tokenizer import tokenize
from u2c.parser import Parser

_PASS = 0; _FAIL = 0; _SKIP = 0

def _case(name, fn):
    global _PASS, _FAIL, _SKIP
    try:
        r = fn()
        if r == 'skip':
            _SKIP += 1; print(f"  SKIP  {name}")
        else:
            _PASS += 1; print(f"  PASS  {name}")
    except Exception as e:
        _FAIL += 1; print(f"  FAIL  {name}: {e}")

def _handler(src):
    return Parser(tokenize(src)).parse_expr()

def _wgpu_device():
    try:
        import wgpu
        a = wgpu.gpu.request_adapter_sync()
        return wgpu.gpu, a.request_device_sync()
    except Exception:
        return None, None

# ── Tier 1: emitted WGSL validates AND runs on a real device ──────────
def t_map_runs():
    import numpy as np
    gpu, dev = _wgpu_device()
    if dev is None: return 'skip'
    import wgpu
    lam = _handler('(px) => px * 3 + 1')
    code = emit_map_shader_from_handler('int32_t', lam)
    data = np.arange(1, 11, dtype=np.int32)
    shader = dev.create_shader_module(code=code)
    in_buf = dev.create_buffer_with_data(data=data.tobytes(),
        usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    out_buf = dev.create_buffer(size=data.nbytes,
        usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    bgl = dev.create_bind_group_layout(entries=[
        {"binding":0,"visibility":wgpu.ShaderStage.COMPUTE,"buffer":{"type":wgpu.BufferBindingType.read_only_storage}},
        {"binding":1,"visibility":wgpu.ShaderStage.COMPUTE,"buffer":{"type":wgpu.BufferBindingType.storage}}])
    bg = dev.create_bind_group(layout=bgl, entries=[
        {"binding":0,"resource":{"buffer":in_buf,"offset":0,"size":data.nbytes}},
        {"binding":1,"resource":{"buffer":out_buf,"offset":0,"size":data.nbytes}}])
    pipe = dev.create_compute_pipeline(
        layout=dev.create_pipeline_layout(bind_group_layouts=[bgl]),
        compute={"module":shader,"entry_point":"main"})
    enc = dev.create_command_encoder(); cp = enc.begin_compute_pass()
    cp.set_pipeline(pipe); cp.set_bind_group(0, bg)
    cp.dispatch_workgroups((len(data)+63)//64); cp.end()
    dev.queue.submit([enc.finish()])
    out = np.frombuffer(dev.queue.read_buffer(out_buf), dtype=np.int32)
    assert (out == data*3+1).all(), f"GPU map wrong: {out.tolist()}"

def t_shaders_validate():
    gpu, dev = _wgpu_device()
    if dev is None: return 'skip'
    for code in (emit_map_shader('int32_t', 'x * 3 + 1'),
                 emit_map_shader('float', 'x * 2.0'),
                 emit_reduce_sum_shader('int32_t')):
        dev.create_shader_module(code=code)  # raises if invalid

# ── Lowering correctness / safety (pure Python, always runs) ──────────
def t_gpu_async_fiber_integration():
    """The +A lowering: a GPU dispatch returns a PENDING FIBER FRAME that U's
    real ready-queue scheduler drives cooperatively -- the readback suspends a
    coroutine instead of blocking on a poll loop. Compiles the glue + U's actual
    scheduler slice + u_gpu_async.h against wgpu-native and RUNS it, asserting:
    (a) the frame is SUSPENDED right after dispatch (non-blocking), (b) a
    concurrent fiber interleaves before the GPU completes, (c) correct result."""
    import os, subprocess, shutil, tempfile
    res = _wgpu_native_paths()
    cc = shutil.which('gcc') or shutil.which('cc')
    rt = os.path.join(os.path.dirname(__file__), '..', 'u2c', 'runtime')
    if res is None or cc is None: return 'skip'
    driver = os.path.join(os.path.dirname(__file__), 'gpu_async_driver.c')
    if not os.path.exists(driver): return 'skip'
    if not os.path.exists(os.path.join(rt, 'u_gpu_async.h')): return 'skip'
    with tempfile.TemporaryDirectory() as td:
        binp = os.path.join(td, 'a.bin')
        r = subprocess.run([cc, '-std=c11', '-I', res, '-I', rt, driver, '-o', binp,
                            '-L', res, '-lwgpu_native-release', '-Wl,-rpath,' + res],
                           capture_output=True, text=True)
        assert r.returncode == 0, "async GPU glue failed to build: " + r.stderr[:200]
        run = subprocess.run([binp], capture_output=True, text=True, timeout=60)
        assert 'CORRECT: 1' in run.stdout, "async GPU integration wrong: " + repr(run.stdout)

def t_tiled_reduce_runs():
    """Tier 1: the workgroup-memory (var<workgroup>) tiled reduction validates
    AND runs on a real device — the data-reuse tier, not just global memory."""
    gpu, dev = _wgpu_device()
    if dev is None: return 'skip'
    import numpy as np, wgpu
    from u2c.codegen.wgsl import emit_tiled_reduce_sum_shader
    code = emit_tiled_reduce_sum_shader('int32_t')
    data = np.arange(1, 129, dtype=np.int32)
    nwg = (len(data)+63)//64
    in_buf = dev.create_buffer_with_data(data=data.tobytes(),
        usage=wgpu.BufferUsage.STORAGE|wgpu.BufferUsage.COPY_SRC)
    part_buf = dev.create_buffer(size=nwg*4,
        usage=wgpu.BufferUsage.STORAGE|wgpu.BufferUsage.COPY_SRC)
    bgl = dev.create_bind_group_layout(entries=[
        {"binding":0,"visibility":wgpu.ShaderStage.COMPUTE,"buffer":{"type":wgpu.BufferBindingType.read_only_storage}},
        {"binding":1,"visibility":wgpu.ShaderStage.COMPUTE,"buffer":{"type":wgpu.BufferBindingType.storage}}])
    bg = dev.create_bind_group(layout=bgl, entries=[
        {"binding":0,"resource":{"buffer":in_buf,"offset":0,"size":data.nbytes}},
        {"binding":1,"resource":{"buffer":part_buf,"offset":0,"size":nwg*4}}])
    pipe = dev.create_compute_pipeline(
        layout=dev.create_pipeline_layout(bind_group_layouts=[bgl]),
        compute={"module":dev.create_shader_module(code=code),"entry_point":"main"})
    enc = dev.create_command_encoder(); cp = enc.begin_compute_pass()
    cp.set_pipeline(pipe); cp.set_bind_group(0,bg); cp.dispatch_workgroups(nwg); cp.end()
    dev.queue.submit([enc.finish()])
    partials = np.frombuffer(dev.queue.read_buffer(part_buf), dtype=np.int32)
    assert int(partials.sum()) == int(data.sum()), f"tiled reduce wrong: {int(partials.sum())}"

def t_lower_rejects_capture():
    try:
        lower_handler_to_wgsl(_handler('(px) => px * gain'))
        assert False, "should reject outer capture"
    except WgslLowerError:
        pass

def t_lower_rejects_impure_call():
    try:
        lower_handler_to_wgsl(_handler('(px) => other(px)'))
        assert False, "should reject a call"
    except WgslLowerError:
        pass

def t_lower_arithmetic():
    pname, body = lower_handler_to_wgsl(_handler('(px) => px * 3 + 1'))
    assert pname == 'px' and '3' in body and '+' in body, body

# ── Tier 2: host C compiles against the REAL webgpu.h ─────────────────
def t_host_c_compiles():
    cc = shutil.which('gcc') or shutil.which('cc')
    hdr = '/tmp/wgpu_headers/webgpu/webgpu.h'
    if not cc or not os.path.exists(hdr): return 'skip'
    host = emit_host_map_c('gpu_map', 'int32_t', emit_map_shader('int32_t', 'x + 1'))
    with tempfile.TemporaryDirectory() as td:
        cp = os.path.join(td, 'h.c'); open(cp, 'w').write(host)
        r = subprocess.run([cc, '-std=c11', '-I', '/tmp/wgpu_headers',
                            '-fsyntax-only', cp], capture_output=True, text=True)
        assert r.returncode == 0, f"host C failed against real webgpu.h: {r.stderr[:200]}"

def _wgpu_native_paths():
    """Locate wgpu-native's bundled lib + headers (shipped with wgpu-py), for
    compiling AND RUNNING the emitted host C. Returns (resource_dir) or None."""
    try:
        import wgpu, os
        d = os.path.join(os.path.dirname(wgpu.__file__), 'resources')
        if (os.path.exists(os.path.join(d, 'libwgpu_native-release.so'))
                and os.path.exists(os.path.join(d, 'webgpu.h'))):
            return d
    except Exception:
        pass
    return None

def t_emitted_host_runs_native():
    """Tier 1 for the WHOLE host: emit the runnable host dispatch, compile+link
    it against real wgpu-native, RUN it, assert correct output. This is the full
    path — upload, dispatch, async mapAsync readback (driven by wgpuDevicePoll),
    download — executing natively, not just compiling against the header."""
    import os, subprocess, shutil, tempfile
    res = _wgpu_native_paths()
    cc = shutil.which('gcc') or shutil.which('cc')
    if res is None or cc is None: return 'skip'
    from u2c.codegen.wgsl import emit_map_shader_from_handler, emit_host_map_runnable_c
    lam = _handler('(px) => px * 3 + 1')
    wgsl = emit_map_shader_from_handler('int32_t', lam)
    host = emit_host_map_runnable_c('u_gpu_map_0', 'int32_t', wgsl)
    main = ('\n#include <stdio.h>\n'
        'extern int32_t* u_gpu_map_0(WGPUInstance, WGPUDevice, WGPUQueue, const int32_t*, uint32_t);\n'
        'typedef struct{WGPUAdapter a;int d;}AR;\n'
        'static void oa(WGPURequestAdapterStatus s,WGPUAdapter a,WGPUStringView m,void*u,void*v){((AR*)u)->a=a;((AR*)u)->d=1;}\n'
        'typedef struct{WGPUDevice dv;int d;}DR;\n'
        'static void od(WGPURequestDeviceStatus s,WGPUDevice dv,WGPUStringView m,void*u,void*v){((DR*)u)->dv=dv;((DR*)u)->d=1;}\n'
        'int main(void){\n'
        '  WGPUInstance inst=wgpuCreateInstance(NULL);\n'
        '  AR ar={0}; WGPURequestAdapterCallbackInfo aci={0}; aci.mode=WGPUCallbackMode_AllowProcessEvents; aci.callback=oa; aci.userdata1=&ar;\n'
        '  wgpuInstanceRequestAdapter(inst,NULL,aci); while(!ar.d) wgpuInstanceProcessEvents(inst);\n'
        '  DR dr={0}; WGPURequestDeviceCallbackInfo dci={0}; dci.mode=WGPUCallbackMode_AllowProcessEvents; dci.callback=od; dci.userdata1=&dr;\n'
        '  wgpuAdapterRequestDevice(ar.a,NULL,dci); while(!dr.d) wgpuInstanceProcessEvents(inst);\n'
        '  WGPUQueue q=wgpuDeviceGetQueue(dr.dv);\n'
        '  int32_t in[10]; for(int i=0;i<10;i++)in[i]=i+1;\n'
        '  int32_t* out=u_gpu_map_0(inst,dr.dv,q,in,10);\n'
        '  int ok=1; for(int i=0;i<10;i++) if(out[i]!=(i+1)*3+1) ok=0;\n'
        '  printf("CORRECT: %d", ok); return ok?0:1;\n}\n')
    with tempfile.TemporaryDirectory() as td:
        cp = os.path.join(td, 'h.c'); open(cp, 'w').write(host + main)
        binp = os.path.join(td, 'h.bin')
        r = subprocess.run([cc, '-std=c11', '-I', res, cp, '-o', binp,
                            '-L', res, '-lwgpu_native-release', '-Wl,-rpath,' + res],
                           capture_output=True, text=True)
        assert r.returncode == 0, f"emitted host failed to build against wgpu-native: {r.stderr[:200]}"
        run = subprocess.run([binp], capture_output=True, text=True, timeout=60)
        assert 'CORRECT: 1' in run.stdout, f"emitted host ran but wrong: {run.stdout!r} {run.stderr[:120]}"

def t_compiler_wiring_emits_kernel():
    from u2c.codegen.generator import transpile_gpu, transpile
    src = 'f scale(data: [I] +R(GPU)) -> [I] +R(GPU)\n\tr => data.map((px) => px * 3 + 1)'
    c, kernels, e, w = transpile_gpu(src, 'g.u')
    assert not e, e
    assert len(kernels) == 1, f"expected 1 GPU kernel, got {len(kernels)}"
    assert 'var<storage' in kernels[0]['wgsl'], "kernel must use storage buffers"
    assert kernels[0]['name'] + '(' in c, "main C must call the host dispatch"
    # Default transpile keeps the CPU fallback (no webgpu.h) so it compiles with gcc.
    c2, e2, w2 = transpile(src, 'g.u')
    assert 'webgpu.h' not in (c2 or ''), "default path must not pull in webgpu.h"

def t_compiler_wgsl_runs_on_device():
    gpu, dev = _wgpu_device()
    if dev is None: return 'skip'
    import numpy as np
    from u2c.codegen.generator import transpile_gpu
    src = 'f scale(data: [I] +R(GPU)) -> [I] +R(GPU)\n\tr => data.map((px) => px * 3 + 1)'
    c, kernels, e, w = transpile_gpu(src, 'g.u')
    # Execute the compiler-emitted WGSL on the device.
    import wgpu
    wgsl = kernels[0]['wgsl']
    data = np.arange(1, 11, dtype=np.int32)
    shader = dev.create_shader_module(code=wgsl)
    in_buf = dev.create_buffer_with_data(data=data.tobytes(),
        usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    out_buf = dev.create_buffer(size=data.nbytes,
        usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    bgl = dev.create_bind_group_layout(entries=[
        {"binding":0,"visibility":wgpu.ShaderStage.COMPUTE,"buffer":{"type":wgpu.BufferBindingType.read_only_storage}},
        {"binding":1,"visibility":wgpu.ShaderStage.COMPUTE,"buffer":{"type":wgpu.BufferBindingType.storage}}])
    bg = dev.create_bind_group(layout=bgl, entries=[
        {"binding":0,"resource":{"buffer":in_buf,"offset":0,"size":data.nbytes}},
        {"binding":1,"resource":{"buffer":out_buf,"offset":0,"size":data.nbytes}}])
    pipe = dev.create_compute_pipeline(
        layout=dev.create_pipeline_layout(bind_group_layouts=[bgl]),
        compute={"module":shader,"entry_point":"main"})
    enc = dev.create_command_encoder(); cp = enc.begin_compute_pass()
    cp.set_pipeline(pipe); cp.set_bind_group(0, bg)
    cp.dispatch_workgroups((len(data)+63)//64); cp.end()
    dev.queue.submit([enc.finish()])
    out = np.frombuffer(dev.queue.read_buffer(out_buf), dtype=np.int32)
    assert (out == data*3+1).all(), f"compiler-wired GPU map wrong: {out.tolist()}"

for nm, fn in [
    ("tier1: emitted host dispatch compiles+links+RUNS against real wgpu-native", t_emitted_host_runs_native),
    ("wiring: transpile_gpu emits a WGSL kernel + host call for +R(GPU).map()", t_compiler_wiring_emits_kernel),
    ("wiring: compiler-emitted WGSL runs correctly on a real device", t_compiler_wgsl_runs_on_device),
    ("tier1: emitted WGSL map runs on a real WebGPU device (px*3+1)", t_map_runs),
    ("tier1: emitted map/reduce shaders validate on device", t_shaders_validate),
    ("tier1: workgroup-memory TILED reduction runs on device (data-reuse tier)", t_tiled_reduce_runs),
    ("plusA: GPU dispatch is a pending fiber driven cooperatively by the scheduler (runs)", t_gpu_async_fiber_integration),
    ("lowering rejects outer-variable capture (stays on CPU)", t_lower_rejects_capture),
    ("lowering rejects an impure call (stays on CPU)", t_lower_rejects_impure_call),
    ("lowering emits WGSL arithmetic from a U handler", t_lower_arithmetic),
    ("tier2: emitted host C compiles against the real webgpu.h", t_host_c_compiles),
]:
    _case(nm, fn)

print(f"\n{_PASS} passed, {_FAIL} failed, {_SKIP} skipped")
sys.exit(1 if _FAIL else 0)
